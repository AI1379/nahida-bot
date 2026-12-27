"""Application-owned performance sampler; independent of the dashboard's polling rate."""

from __future__ import annotations

import asyncio
import math
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import psutil
import structlog

from nahida_bot.core.config import Settings
from nahida_bot.core.performance.events import METRICS, Sink
from nahida_bot.core.performance.models import Dashboard, Instance, Report, Sample, iso
from nahida_bot.core.performance.store import History, Observation
from nahida_bot.version import BASE_VERSION

logger = structlog.get_logger(__name__)
_MAX_PENDING = 2048


def _revision() -> str:
    """Read HEAD once, without scanning a large checkout for dirty files."""
    release = os.getenv("NAHIDA_BOT_VERSION", "")
    if re.fullmatch(r"[A-Za-z0-9._+-]{1,80}", release):
        return release
    try:
        revision = subprocess.check_output(
            ["git", "rev-parse", "--short=8", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return BASE_VERSION
    return revision if re.fullmatch(r"[0-9a-f]{8,64}", revision) else BASE_VERSION


@dataclass(slots=True)
class _Turn:
    calls: int = 0
    provider_ms: float = 0
    has_tool: bool = False
    retried: bool = False


class ProcessSampler:
    """Retain the process between reads. psutil's first CPU reading is not a measurement."""

    def __init__(self, db_path: str):
        self._process: psutil.Process | None = None
        self._wal = None if db_path == ":memory:" else Path(db_path + "-wal")

    def fill(self, sample: Sample) -> None:
        if self._process is None:
            self._process = psutil.Process()
            self._process.cpu_percent(None)
        else:
            sample.cpu_percent = self._process.cpu_percent(None)
        proc = self._process
        sample.rss_bytes = proc.memory_info().rss
        sample.threads = proc.num_threads()
        with suppress(OSError, psutil.Error, AttributeError, NotImplementedError):
            sample.uss_bytes = proc.memory_full_info().uss
        with suppress(OSError, psutil.Error, AttributeError, NotImplementedError):
            handles = getattr(
                proc, "num_handles" if sys.platform == "win32" else "num_fds"
            )
            sample.handles = handles()
        if self._wal is not None:
            try:
                sample.wal_bytes = self._wal.stat().st_size
            except FileNotFoundError:
                sample.wal_bytes = 0


class PerformanceMonitor:
    """The event loop owns the buffers. No identity or raw payload is sent to History."""

    def __init__(self, settings: Settings, admission: Callable[[], dict[str, int]]):
        cfg = settings.performance
        self.enabled = cfg.enabled and settings.webapi.enabled
        self.interval = cfg.interval_seconds
        self._admission = admission
        self._sampler = ProcessSampler(settings.db_path)
        path = None
        if self.enabled and cfg.persistent and settings.db_path != ":memory:":
            path = Path(settings.db_path + ".performance.sqlite3")
        self._history = History(
            path, max_mib=cfg.max_mib, retention_hours=cfg.retention_hours
        )
        self._pending: list[Observation] = []
        self._dropped = 0
        self._turns: dict[str, _Turn] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._heartbeat: asyncio.TimerHandle | None = None
        self._lag: float | None = None
        self.latest: Sample | None = None
        self._query_lock = asyncio.Lock()
        self._cache: dict[tuple[int, str | None], Dashboard] = {}
        stamp = iso(time.time())
        host = sys.modules.get("nahida_exec_native")
        self.instance = Instance(
            id=uuid4().hex[:16],
            revision=BASE_VERSION,
            host="rust" if getattr(host, "BUILTIN_EMBEDDED", False) else "python",
            runner=settings.execution.runner_backend,
            supervisor=settings.execution.supervisor_backend,
            started_at=stamp,
            last_seen=stamp,
        )

    @property
    def sink(self) -> Sink | None:
        return self.record if self.enabled else None

    def record(
        self, metric: str, value_ms: float, failed: bool, trace_id: str | None
    ) -> None:
        if not self.enabled or self._stop.is_set() or metric not in METRICS:
            return
        if value_ms < 0 or not math.isfinite(value_ms):
            return
        stamp = time.time()
        self._add(stamp, metric, value_ms, failed)
        # Only the serial model attempts can be subtracted. Parallel tools can
        # overlap; subtracting their sum would fabricate negative host times.
        if trace_id and metric in ("provider_ms", "tool_ms", "agent_ms"):
            self._track_turn(trace_id, metric, stamp, value_ms, failed)

    def _track_turn(
        self, trace_id: str, metric: str, stamp: float, ms: float, failed: bool
    ) -> None:
        if metric == "agent_ms":
            turn = self._turns.pop(trace_id, None)
            if not turn or not turn.calls:
                return
            if turn.provider_ms <= ms:
                self._add(stamp, "agent_non_provider_ms", ms - turn.provider_ms, failed)
            if not failed:
                simple = turn.calls == 1 and not turn.has_tool and not turn.retried
                self._add(
                    stamp, "single_turn_ms" if simple else "multi_turn_ms", ms, False
                )
            return
        if trace_id not in self._turns and len(self._turns) >= 1024:
            self._dropped += 1
            return
        turn = self._turns.setdefault(trace_id, _Turn())
        if metric == "tool_ms":
            turn.has_tool = True
        else:
            turn.calls += 1
            turn.provider_ms += ms
            turn.retried |= failed

    def _add(self, stamp: float, metric: str, ms: float, failed: bool) -> None:
        if len(self._pending) >= _MAX_PENDING:
            self._dropped += 1
            return
        self._pending.append((stamp, metric, round(ms, 3), bool(failed)))

    def _resources(self, sample: Sample) -> None:
        with suppress(psutil.Error, OSError, NotImplementedError):
            self._sampler.fill(sample)
        native = sys.modules.get("nahida_exec_native")
        metrics = getattr(native, "runtime_metrics", None)
        if callable(metrics) and (
            self.instance.host == "rust" or self.instance.runner == "rust"
        ):
            with suppress(Exception):
                values = metrics()
                if (
                    isinstance(values, tuple)
                    and len(values) == 3
                    and all(type(v) is int and v >= 0 for v in values)
                ):
                    sample.tokio_tasks, sample.tokio_queue, sample.tokio_workers = (
                        values
                    )

    async def sample(self, lag_ms: float | None = None) -> None:
        if not self.enabled:
            return
        stamp = time.time()
        sample = Sample(
            at=iso(stamp), async_tasks=len(asyncio.all_tasks()), loop_lag_ms=lag_ms
        )
        if lag_ms is not None:
            self._add(stamp, "loop_lag_ms", lag_ms, False)
        with suppress(Exception):
            state = self._admission()
            sample.exec_running = state["running"]
            sample.exec_queued = state["queued"]
            sample.exec_quarantined = state["quarantined"]
        batch, self._pending = self._pending, []
        dropped, self._dropped = self._dropped, 0
        try:
            await asyncio.to_thread(self._resources, sample)
            await asyncio.to_thread(
                self._history.append, self.instance, stamp, sample, batch, dropped
            )
        except Exception:
            self._dropped += len(batch) + dropped
            logger.warning("performance.sample_failed")
        else:
            self.latest = sample
            self._cache.clear()

    async def start(self) -> None:
        if not self.enabled or self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="nahida:performance")

    def _beat(self, loop: asyncio.AbstractEventLoop, expected: float) -> None:
        """Peak overshoot of a cheap 250 ms timer, not the sampler's disk latency."""
        if self._stop.is_set():
            return
        now = time.perf_counter()
        self._lag = max(self._lag or 0.0, (now - expected) * 1000)
        self._heartbeat = loop.call_later(0.25, self._beat, loop, now + 0.25)

    async def _run(self) -> None:
        with suppress(Exception):
            self.instance.revision = await asyncio.to_thread(_revision)
        await self.sample()
        loop = asyncio.get_running_loop()
        self._heartbeat = loop.call_later(
            0.25, self._beat, loop, time.perf_counter() + 0.25
        )
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), self.interval)
            except TimeoutError:
                lag, self._lag = self._lag, None
                await self.sample(round(lag, 3) if lag is not None else None)
        if self._pending or self._dropped:
            await self.sample()

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        try:
            await self._task
        except Exception:
            logger.warning("performance.sampler_stopped")
        finally:
            if self._heartbeat is not None:
                self._heartbeat.cancel()
                self._heartbeat = None
            self._task = None
            self._turns.clear()
            self._cache.clear()
            with suppress(Exception):
                await asyncio.to_thread(self._history.close)

    async def dashboard(self, minutes: int, baseline_id: str | None) -> Dashboard:
        if not self.enabled:
            return Dashboard(
                enabled=False,
                persistent=False,
                interval_seconds=self.interval,
                window_minutes=minutes,
                generated_at=iso(time.time()),
                current=Report(instance=self.instance),
            )
        key = (minutes, baseline_id)
        async with self._query_lock:
            if key in self._cache:
                return self._cache[key]
            latest = self.latest
            result = await asyncio.to_thread(
                self._history.dashboard,
                self.instance,
                time.time(),
                minutes,
                baseline_id,
                self.interval,
            )
            if latest is self.latest and len(self._cache) < 8:
                self._cache[key] = result
            return result
