"""Rust owns grants; asyncio owns wake-ups, cancellation and the storage adapter."""

from __future__ import annotations

import asyncio
import importlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from nahida_bot.core.performance.events import observe
from nahida_bot.core.task_runtime.deadlines import remaining_seconds
from nahida_bot.core.task_runtime.effects import digest
from nahida_bot.core.task_runtime.slices import Phase, SessionLane, WorkItem
from nahida_bot.core.task_runtime.stop import StopSignal, combine_stops
from nahida_bot.db.repositories.coordination import (
    CoordinationConflict,
    CoordinationStore,
)

if TYPE_CHECKING:
    from nahida_bot.agent.providers import ProviderResponse


class SessionCapacityError(RuntimeError):
    """The lane rejected a new turn before a decision or action could start."""


def require_native() -> ModuleType:
    """An explicitly selected backend is mandatory, including after a restart."""
    try:
        module = importlib.import_module("nahida_exec_native")
    except ImportError as exc:
        raise RuntimeError(
            "Rust coordination requires the matching M4 native module"
        ) from exc
    if getattr(module, "COORDINATION_API_VERSION", None) != 1 or not all(
        callable(getattr(module, name, None))
        for name in ("SessionLane", "TaskGraph", "PermitPool")
    ):
        raise RuntimeError(
            "Incompatible M4 coordination API; rebuild the host or wheel"
        )
    return module


@dataclass(slots=True)
class TurnVerdict:
    """Exhausting a generator is not evidence of model success."""

    status: Literal["failed", "cancelled", "succeeded"] = "failed"


def _number(*parts: object) -> int:
    # Local scheduling labels only. Never use them for authorization or durable keys.
    return int(digest(*parts)[:16], 16)


@dataclass(slots=True)
class _Driver:
    task_id: str
    ticket: Any = None
    grant: Any = None
    batch: Any = None
    calls: int = 0
    whole: bool = False
    success: bool = False


class NativeSessionLane(SessionLane):
    """One incarnation per final session key. Never enter SessionLane._dispatch."""

    def __init__(
        self, session_id: str, store: CoordinationStore, limit: int, blocked: set[str]
    ):
        super().__init__()  # public timeline, attention and side-effect lock
        self._session = digest("session", session_id)
        self._core = require_native().SessionLane(
            uuid4().int, _number(session_id), limit
        )
        self._store = store
        self._blocked = blocked
        self._drivers: dict[WorkItem, _Driver] = {}
        self._wakes: dict[int, tuple[WorkItem, asyncio.Future[bool]]] = {}
        self._version: int | None = None
        self._record_lock = asyncio.Lock()

    @property
    def queued(self) -> int:
        return len(self._wakes)

    def _check(self) -> None:
        if self._session in self._blocked:
            raise RuntimeError("Session awaiting coordination reconciliation")

    def _block(self) -> None:
        # A weak lane may disappear. Keep the interlock at tracker lifetime.
        self._blocked.add(self._session)
        for work in self._drivers:
            work.stop.set()

    def accept_revision(self, item: WorkItem) -> bool:
        driver = self._drivers.get(item)
        if driver is None or driver.ticket is None:
            return True
        if driver.whole or self._core.stopped(driver.ticket):
            return False
        self._core.amend(driver.ticket, item.revision)
        return True

    def _pump(self) -> None:
        self._core.advance(time.monotonic_ns())
        # Remove stopped waiters before asking Rust to choose. They cannot
        # spend a turn in the fairness rotation or hold the next lease.
        for number, (item, wake) in list(self._wakes.items()):
            task = self._drivers[item].ticket
            if item.stop.is_set() or item.invalidated or self._core.stopped(task):
                self._core.stop(task)
                item.stop.set()
                del self._wakes[number]
                if not wake.done():
                    wake.set_result(False)
        if not self._wakes or self._session in self._blocked:
            return
        grant = self._core.grant()
        if grant is not None:
            item, wake = self._wakes.pop(grant.number)
            self._drivers[item].grant = grant
            wake.set_result(True)

    def _enqueue(
        self, item: WorkItem, driver: _Driver, remaining: float | None
    ) -> None:
        now = time.monotonic_ns()
        self._core.advance(now)
        if driver.ticket is None:
            deadline = (1 << 64) - 1
            if remaining is not None:
                deadline = min(deadline, now + max(1, int(remaining * 1e9)))
            requests = [_number(item.owner, mid) for mid in item.message_ids if mid]
            try:
                driver.ticket = self._core.submit(
                    _number(item.owner),
                    requests or [_number(driver.task_id)],
                    item.proactive,
                    deadline,
                )
            except (BlockingIOError, RuntimeError) as exc:
                # Earlier M4 v1 bindings used RuntimeError for every transition.
                if not isinstance(exc, BlockingIOError) and exc.args != (
                    "session transition rejected: Capacity",
                ):
                    raise
                raise SessionCapacityError("Session capacity reached") from exc
            # Corrections may arrive while context preparation is still running.
            for revision in range(item.revision):
                self._core.amend(driver.ticket, revision)
        elif driver.batch is not None:
            if self._core.stopped(driver.ticket):
                item.stop.set()
                return
            if driver.calls or not self._core.receipt(driver.batch, 0):
                raise RuntimeError("Cannot resume before tool receipts are complete")
            driver.batch = None
        else:
            raise RuntimeError("Duplicate decision request")

    @asynccontextmanager
    async def decision(
        self, item: WorkItem, *, stop: StopSignal | None = None
    ) -> AsyncIterator[bool]:
        self._check()
        driver = self._drivers[item]
        signal = combine_stops(stop, item.stop)
        remaining = remaining_seconds()
        if signal.is_set() or item.invalidated or remaining == 0:
            item.stop.set()
            yield False
            return
        item.phase = Phase.READY
        start = time.perf_counter()
        self._enqueue(item, driver, remaining)
        if item.stop.is_set():
            yield False
            return
        wake = asyncio.get_running_loop().create_future()
        number = driver.ticket.number
        self._wakes[number] = item, wake
        stopped = None
        try:
            self._pump()
            if not wake.done():
                stopped = asyncio.create_task(signal.wait())
                await asyncio.wait(
                    (wake, stopped),
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            if (
                not wake.done()
                or not wake.result()
                or signal.is_set()
                or item.invalidated
            ):
                item.stop.set()
                yield False
                return
            item.decisions += 1
            item.phase = Phase.DECIDING
            observe(
                "slice_first_ms" if item.decisions == 1 else "slice_resume_ms",
                (time.perf_counter() - start) * 1000,
            )
            if driver.whole:
                await self._record(item, "turn", digest(driver.task_id, "turn"))
            yield not signal.is_set()
        finally:
            self._wakes.pop(number, None)
            if stopped is not None:
                stopped.cancel()
            if driver.grant is None:
                self._core.stop(driver.ticket)
            elif (
                not driver.whole
                and item.phase != Phase.DELIVERING
                and not item.stop.is_set()
            ):
                # No tool may be authorized from a superseded response.
                if not self._core.current(driver.grant):
                    driver.calls = 0
                driver.batch = self._core.pause(driver.grant, driver.calls)
                driver.grant = None
            self._pump()
            if stopped is not None:
                await asyncio.gather(stopped, return_exceptions=True)

    async def _record(self, item: WorkItem, stage: str, fingerprint: str) -> None:
        driver = self._drivers[item]
        revision = item.revision
        commit_id = digest(driver.task_id, item.decisions, stage)
        async with self._record_lock:
            self._check()
            if self._version is None:
                self._version = await self._store.version(self._session)
            for attempt in range(2):
                try:
                    self._version = await self._store.commit_decision(
                        session_id=self._session,
                        commit_id=commit_id,
                        task_id=driver.task_id,
                        revision=revision,
                        expected_version=self._version,
                        fingerprint=fingerprint,
                    )
                    return
                except CoordinationConflict:
                    self._block()
                    raise
                except Exception:
                    # Repeat only the identical idempotent write after a lost
                    # commit acknowledgement. Never repeat model or tool I/O.
                    if attempt:
                        self._block()
                        raise
                except asyncio.CancelledError:
                    # Resolve from the durable head on the next operation.
                    self._version = None
                    raise

    async def record_decision(
        self, item: WorkItem, revision: int, response: ProviderResponse
    ) -> bool:
        driver = self._drivers[item]
        calls = response.tool_calls
        if len(calls) > 255:
            raise ValueError("Native batch exceeds the session limit")

        def current() -> bool:
            self._core.advance(time.monotonic_ns())
            if self._core.stopped(driver.ticket):
                item.stop.set()
            return (
                not item.stop.is_set()
                and not item.invalidated
                and item.revision == revision
                and self._core.current(driver.grant)
            )

        if not current():
            return False
        await self._record(
            item,
            "model",
            digest(response.content, [(c.call_id, c.name, c.arguments) for c in calls]),
        )
        if not current():
            return False
        driver.calls = len(calls)
        return True

    def accept_batch(self, item: WorkItem, count: int) -> None:
        """Python has verified the ordered tool_call_ids; Rust owns the barrier."""
        driver = self._drivers[item]
        if driver.batch is None and (item.stop.is_set() or item.invalidated):
            # Stop raced the durable model commit; no tool was dispatched.
            return
        if not driver.calls and (
            item.stop.is_set() or item.invalidated or item.revision
        ):
            return
        if driver.batch is None or count != driver.calls:
            raise RuntimeError("Native batch receipt mismatch")
        for slot in range(1, count + 1):
            if self._core.receipt(driver.batch, slot):
                raise RuntimeError("Premature native resume")
        driver.calls = 0

    async def _finish(self, item: WorkItem, driver: _Driver) -> None:
        if driver.ticket is None:
            return
        if (
            driver.grant is None
            or item.stop.is_set()
            or item.invalidated
            or not self._core.current(driver.grant)
        ):
            self._core.stop(driver.ticket)
        self._core.seal(driver.ticket, driver.grant, driver.success)
        await self._record(
            item, "terminal", digest(driver.success, self._core.stopped(driver.ticket))
        )
        self._core.committed(driver.ticket)

    @asynccontextmanager
    async def drive(
        self,
        work: WorkItem,
        *,
        whole: bool,
        task_id: str | None = None,
        verdict: TurnVerdict | None = None,
    ) -> AsyncIterator[bool]:
        self._check()
        if work.lane is not self or work in self._drivers:
            raise RuntimeError("Duplicate or foreign session driver")
        driver = self._drivers[work] = _Driver(
            whole=whole, task_id=task_id or uuid4().hex
        )
        try:
            if whole:
                async with self.decision(work) as granted:
                    yield granted
            else:
                yield True
            driver.success = verdict is None or verdict.status == "succeeded"
            if verdict and verdict.status == "cancelled":
                work.stop.set()
        finally:
            # Never allow observer cancellation to interrupt terminal storage
            # or to grant a second decision before the first one has drained.
            finish = asyncio.create_task(self._finish(work, driver))
            cancelled = False
            try:
                while not finish.done():
                    try:
                        await asyncio.shield(finish)
                    except asyncio.CancelledError:
                        cancelled = True
                finish.result()
            except BaseException:
                self._block()
                raise
            finally:
                del self._drivers[work]
                self._pump()
            if cancelled:
                raise asyncio.CancelledError
