"""Shared local execution budget and asynchronous supervisor client."""

from __future__ import annotations

import asyncio
import json
import math
import subprocess
import sys
import threading
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from time import monotonic
from typing import Any

import psutil
import structlog
from pydantic import BaseModel, ConfigDict, NonNegativeInt, PositiveFloat, PositiveInt

from nahida_bot.core.config import ExecutionConfig
from nahida_bot.core.context import current_session
from nahida_bot.core.exec_process import cleanup_confirmed
from nahida_bot.core.task_runtime import (
    AdmissionError,
    ExecutionAdmission,
    remaining_seconds,
)
from nahida_bot.core.task_runtime.admission import ServiceClass
from nahida_bot.core.task_runtime.slices import group_tool_active

EXEC_CLEANUP_BUDGET_SECONDS = 30.0
_MAX_REQUEST_BYTES = 1_048_576
_SELF_CHECK_TIMEOUT_SECONDS = 10.0
_SELF_CHECKS: dict[tuple[str, int, int], str | None] = {}
_SELF_CHECK_LOCK = threading.Lock()
logger = structlog.get_logger(__name__)


def _verify_supervisor(path: str) -> str | None:
    """Run the binary's isolated self-check before accepting traffic."""
    if not path:
        return "execution.supervisor_path is required for the rust backend"
    expected_platform = {"win32": "windows", "linux": "linux"}.get(sys.platform)
    if expected_platform is None:
        return f"rust supervisor is not validated on {sys.platform}"
    binary = Path(path)
    try:
        stat = binary.stat()
    except OSError as exc:
        return f"rust supervisor is not available: {exc}"
    if not binary.is_file():
        return f"rust supervisor is not a file: {binary}"
    key = (str(binary.resolve()), stat.st_mtime_ns, stat.st_size)
    with _SELF_CHECK_LOCK:
        if key in _SELF_CHECKS:
            return _SELF_CHECKS[key]
        try:
            completed = subprocess.run(
                [str(binary), "--self-check"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_SELF_CHECK_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            result = f"rust supervisor self-check failed: {exc}"
        else:
            result = _parse_self_check(completed, expected_platform)
        _SELF_CHECKS[key] = result
        return result


def _parse_self_check(
    completed: subprocess.CompletedProcess[str], expected_platform: str
) -> str | None:
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        return f"rust supervisor self-check exited {completed.returncode}: {detail}"
    try:
        report = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        return f"rust supervisor self-check returned invalid JSON: {exc}"
    if (
        not isinstance(report, dict)
        or report.get("schema") != 1
        or report.get("ok") is not True
        or report.get("platform") != expected_platform
    ):
        return f"rust supervisor self-check returned an invalid report: {report!r}"
    return None


class ExecOutcome(StrEnum):
    """Decisions shared by interactive execution and scheduled scripts."""

    DEFERRED = "deferred"
    REJECTED = "rejected"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"


def classify_execution(
    reason: str,
    returncode: int | None,
    started: bool | None,
    cleanup_succeeded: bool | None,
) -> ExecOutcome:
    """Only a known, completed attempt can justify an Agent fallback."""
    if cleanup_succeeded is False:
        return ExecOutcome.INDETERMINATE
    if started is False and returncode is None:
        if reason in {
            "busy",
            "queue_full",
            "queue_timeout",
            "execution_unavailable",
            "host_memory_pressure",
        }:
            return ExecOutcome.DEFERRED
        if reason in {"request_too_large", "spawn_error"}:
            return ExecOutcome.REJECTED
    # Older in-process callers only reported the exit code. The wire decoder
    # requires explicit startup and cleanup evidence from both supervisors.
    if started is False or type(returncode) is not int:
        return ExecOutcome.INDETERMINATE
    if (reason == "completed" and returncode == 0) or (
        reason == "timeout" and returncode == 0 and cleanup_succeeded is True
    ):
        return ExecOutcome.SUCCEEDED
    if (reason == "exit_error" and returncode != 0) or reason in {
        "timeout",
        "memory_limit_exceeded",
        "process_limit_exceeded",
        "host_memory_pressure",
    }:
        return ExecOutcome.FAILED
    return ExecOutcome.INDETERMINATE


class ExecCommandError(RuntimeError):
    """A command failure the tool adapter must not classify as success."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ExecResult:
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    termination_reason: str = "completed"
    truncated: bool = False
    peak_rss_bytes: int = 0
    error: str = ""
    started: bool | None = None
    queue_wait_seconds: float = 0.0
    cleanup_succeeded: bool | None = None
    cleanup_watch: list[tuple[int, float]] | None = None
    execution_timeout_seconds: float | None = None

    @property
    def outcome(self) -> ExecOutcome:
        return classify_execution(
            self.termination_reason,
            self.returncode,
            self.started,
            self.cleanup_succeeded,
        )

    @property
    def succeeded(self) -> bool:
        return self.outcome is ExecOutcome.SUCCEEDED

    @property
    def memory_limited(self) -> bool:
        return self.termination_reason == "memory_limit_exceeded"


class ExecCancelledError(asyncio.CancelledError):
    """Cancellation that keeps the supervisor's final result when available."""

    def __init__(self, result: ExecResult | None = None) -> None:
        super().__init__()
        self.result = result


class _SupervisorReply(BaseModel):
    """Only the worker's fields are allowed on the pipe, including on failure."""

    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, hide_input_in_errors=True
    )
    returncode: int | None
    stdout: str
    stderr: str
    termination_reason: str
    truncated: bool
    peak_rss_bytes: NonNegativeInt
    error: str
    started: bool
    cleanup_succeeded: bool
    cleanup_watch: list[tuple[PositiveInt, PositiveFloat]] | None = None


class ExecRunner:
    """Application-owned budget shared by tools and scheduled commands.

    Memory is sampled by a separate process, including while the bot's event
    loop is blocked. This is accident protection, not a hard memory sandbox.
    """

    def __init__(
        self,
        *,
        config: ExecutionConfig | None = None,
        **overrides: Any,
    ) -> None:
        # Keep keyword construction for existing embedders; validate in one model.
        values = config.model_dump() if config is not None else {}
        policy = ExecutionConfig(**(values | overrides))
        self.memory_limit_mb = policy.memory_limit_mb
        self.startup_memory_mb = min(policy.startup_memory_mb, policy.memory_limit_mb)
        self.min_available_memory_mb = policy.min_available_memory_mb
        self.queue_timeout_seconds = policy.queue_timeout_seconds
        self.default_timeout_seconds = policy.default_timeout_seconds
        self.max_timeout_seconds = policy.max_timeout_seconds
        self.supervisor_backend = policy.supervisor_backend
        self.supervisor_path = policy.supervisor_path
        self._unavailable_error: str | None = None
        if self.supervisor_backend == "rust":
            self._unavailable_error = _verify_supervisor(self.supervisor_path)
            if self._unavailable_error is not None:
                logger.warning(
                    "exec_runner.supervisor_unavailable",
                    backend=self.supervisor_backend,
                    path=self.supervisor_path,
                    error=self._unavailable_error,
                )
        self.admission = ExecutionAdmission(
            policy.max_concurrency,
            policy.max_queued,
            policy.max_queued_per_owner,
            memory_available=self._memory_available
            if self.min_available_memory_mb
            else None,
        )
        self._processes: dict[object, psutil.Process | None] = {}
        self._cleanup_watches: dict[object, list[tuple[int, float]]] = {}
        self._limits = {
            "memory_bytes": policy.memory_limit_mb * 1024 * 1024,
            "reserve_bytes": policy.min_available_memory_mb * 1024 * 1024,
            "interval": policy.check_interval_seconds,
            "output_bytes": policy.max_output_bytes,
            "max_processes": policy.max_processes,
        }

    async def run(
        self,
        command: str,
        *,
        timeout: float,
        cwd: str | None,
        env: dict[str, str] | None,
        owner: str | None = None,
        service_class: ServiceClass | None = None,
    ) -> ExecResult:
        if self._unavailable_error is not None:
            return ExecResult(
                termination_reason="execution_unavailable",
                error=self._unavailable_error,
                started=False,
            )
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        if (
            len(command) > _MAX_REQUEST_BYTES
            or len(self._request(command, timeout=timeout, cwd=cwd, env=env))
            >= _MAX_REQUEST_BYTES
        ):
            return ExecResult(
                termination_reason="request_too_large",
                started=False,
                error="Execution request exceeds the 1 MiB supervisor budget",
            )
        owner, service_class = self._submission_identity(owner, service_class)
        self._recover_finished_commands()
        queued_at = monotonic()
        remaining = remaining_seconds()
        queue_budget = (
            min(self.queue_timeout_seconds, remaining)
            if remaining is not None
            else self.queue_timeout_seconds
        )
        try:
            async with self.admission.slot(owner, service_class, queue_budget) as lease:
                waited = monotonic() - queued_at
                if waited >= queue_budget:
                    raise AdmissionError(
                        "queue_timeout", "Execution queue budget expired"
                    )
                result = await self._run_reserved(
                    command,
                    timeout=timeout,
                    cwd=cwd,
                    env=env,
                    lease=lease,
                )
                result = replace(result, queue_wait_seconds=waited)
        except AdmissionError as exc:
            result = ExecResult(
                termination_reason=exc.code,
                error=str(exc),
                started=False,
                queue_wait_seconds=monotonic() - queued_at,
            )
        logger.debug(
            "exec_runner.finished",
            service_class=service_class,
            reason=result.termination_reason,
            started=result.started,
            peak_rss_bytes=result.peak_rss_bytes,
            queue_wait_seconds=round(result.queue_wait_seconds, 3),
            admission=self.admission.snapshot,
        )
        return result

    def _recover_finished_commands(self) -> None:
        # The worker supplies a watch only after killing the process group
        # and reaping its leader. A missing supervisor alone proves nothing.
        for lease, watch in list(self._cleanup_watches.items()):
            if cleanup_confirmed(watch):
                del self._cleanup_watches[lease]
                self._processes.pop(lease, None)
                self.admission.release_quarantine(lease)
                logger.info(
                    "exec_runner.slot_recovered", admission=self.admission.snapshot
                )

    def _quarantine_lease(
        self,
        lease: object,
        reason: str,
        watch: list[tuple[int, float]] | None = None,
    ) -> None:
        self.admission.quarantine(lease)
        if watch:
            self._cleanup_watches[lease] = watch
        logger.warning(
            "exec_runner.slot_quarantined",
            reason=reason,
            can_recheck=bool(watch),
            admission=self.admission.snapshot,
        )

    def _settle_execution(self, lease: object, result: ExecResult) -> None:
        if result.outcome is ExecOutcome.INDETERMINATE and (
            result.cleanup_succeeded is not True
            or result.termination_reason == "cleanup_failed"
        ):
            self._quarantine_lease(
                lease, result.termination_reason, result.cleanup_watch
            )

    @staticmethod
    def _submission_identity(
        owner: str | None,
        service_class: ServiceClass | None,
    ) -> tuple[str, ServiceClass]:
        context = current_session.get()
        owner = owner or (
            context.actor_account_key or context.session_id if context else "internal"
        )
        if service_class is None:
            background = (
                group_tool_active.get()
                or context is not None
                and (
                    context.platform == "agent"
                    or context.origin
                    in {"cron_trigger", "subagent_task", "proactive_join"}
                )
            )
            service_class = "background" if background else "interactive"
        return owner, service_class

    async def _run_reserved(
        self,
        command: str,
        *,
        timeout: float,
        cwd: str | None,
        env: dict[str, str] | None,
        lease: object,
    ) -> ExecResult:
        remaining = remaining_seconds()
        if remaining is not None:
            # Leave a bounded share for teardown even on a short parent deadline.
            timeout = min(timeout, remaining - min(15.0, remaining * 0.1))
        if timeout <= 0:
            return ExecResult(
                termination_reason="queue_timeout",
                started=False,
                error="Parent deadline expired before execution",
            )
        self._processes[lease] = None
        try:
            result = await self._run(
                command, timeout=timeout, cwd=cwd, env=env, reservation=lease
            )
            self._settle_execution(lease, result)
            return replace(result, execution_timeout_seconds=timeout)
        except Exception:
            self.admission.quarantine(lease)
            raise
        finally:
            if not self.admission.is_quarantined(lease):
                self._processes.pop(lease, None)

    def resolve_tool_timeout(self, requested: float | None = None) -> float:
        value = self.default_timeout_seconds if requested is None else requested
        if not math.isfinite(value):
            raise ValueError("timeout must be finite")
        return min(max(value, 1.0), self.max_timeout_seconds)

    def tool_budget_seconds(self, requested: float | None = None) -> float:
        return (
            self.resolve_tool_timeout(requested)
            + self.queue_timeout_seconds
            + EXEC_CLEANUP_BUDGET_SECONDS
        )

    def _memory_available(self, active: int) -> bool:
        """Charge startup headroom for each grant, including not-yet-resumed ones."""
        startup = self.startup_memory_mb * 1024 * 1024
        try:
            available = psutil.virtual_memory().available
        except (OSError, psutil.Error):
            return False
        headroom = available - self._limits["reserve_bytes"] - startup
        if headroom < 0:
            return False
        # Avoid walking process trees unless RSS credit could change the verdict.
        outstanding = active * startup
        if headroom >= outstanding:
            return True
        for process in self._processes.values():
            if process is not None:
                try:
                    rss = process.memory_info().rss + sum(
                        child.memory_info().rss
                        for child in process.children(recursive=True)
                    )
                except (OSError, psutil.Error):
                    continue
                outstanding -= min(startup, rss)
                if headroom >= outstanding:
                    return True
        return False

    def _request(
        self,
        command: str,
        *,
        timeout: float,
        cwd: str | None,
        env: dict[str, str] | None,
    ) -> bytes:
        return (
            json.dumps(
                dict(
                    command=command,
                    timeout=timeout,
                    cwd=cwd,
                    env=env,
                    limits=self._limits,
                )
            )
            + "\n"
        ).encode()

    async def _run(
        self,
        command: str,
        *,
        timeout: float,
        cwd: str | None,
        env: dict[str, str] | None,
        reservation: object | None = None,
    ) -> ExecResult:
        # Only the command receives build_exec_env() and the workspace cwd.
        creation = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *self._supervisor_command(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=0x08000000 if sys.platform == "win32" else 0,
                start_new_session=sys.platform != "win32",
            )
        )
        proc: asyncio.subprocess.Process | None = None
        response: asyncio.Task[tuple[str, str]] | None = None
        result: ExecResult | None = None
        cancelled = False
        request_sent = False
        cleanup_error: Exception | None = None

        async def reply_result(wait_seconds: float) -> ExecResult:
            assert proc is not None and response is not None
            try:
                raw, diagnostic = await asyncio.wait_for(
                    asyncio.shield(response), wait_seconds
                )
            except (OSError, ValueError, TypeError, TimeoutError) as exc:
                return ExecResult(termination_reason="supervisor_error", error=str(exc))
            return self._result_from_reply(proc, raw, diagnostic)

        try:
            # Retain the process even if cancellation arrives during creation.
            proc = await asyncio.shield(creation)
            assert proc is not None
            if reservation is not None:
                try:
                    self._processes[reservation] = psutil.Process(proc.pid)
                except psutil.Error:
                    pass  # Keep the full reservation if observation is unavailable.
            assert proc.stdin is not None
            proc.stdin.write(self._request(command, timeout=timeout, cwd=cwd, env=env))
            request_sent = True
            await proc.stdin.drain()
            response = asyncio.create_task(self._read_response(proc))
            try:
                raw, diagnostic = await asyncio.wait_for(
                    asyncio.shield(response), timeout + 15
                )
            except asyncio.CancelledError:
                cancelled = True
            else:
                result = self._result_from_reply(proc, raw, diagnostic)
        except asyncio.CancelledError:
            cancelled = True
            if proc is None:
                try:
                    await self._wait_retained(creation)
                    proc = creation.result()
                except OSError:
                    pass
        except (OSError, ValueError, TypeError, TimeoutError) as exc:
            result = ExecResult(termination_reason="supervisor_error", error=str(exc))
        finally:
            try:
                if proc is not None:
                    cleanup = asyncio.create_task(self._close_supervisor(proc))
                    interrupted = await self._wait_retained(cleanup)
                    cancelled = cancelled or interrupted
                    try:
                        cleanup.result()
                    except Exception as exc:
                        cleanup_error = exc
                    # Cancellation is not allowed to discard the final evidence
                    # from a supervisor that may have failed to clean up.
                    if result is None and response is not None:
                        collector = asyncio.create_task(reply_result(2.0))
                        interrupted = await self._wait_retained(collector)
                        cancelled = cancelled or interrupted
                        try:
                            result = collector.result()
                        except Exception as exc:
                            cleanup_error = cleanup_error or exc
                    elif result is None and request_sent:
                        result = ExecResult(
                            termination_reason="supervisor_error",
                            error="Supervisor produced no reply",
                        )
            finally:
                if response is not None:
                    response.cancel()
                    await asyncio.gather(response, return_exceptions=True)

        if cleanup_error is not None:
            if reservation is not None:
                self._quarantine_lease(reservation, "cleanup_failed")
            if cancelled:
                raise ExecCancelledError(result)
            raise cleanup_error
        if cancelled:
            if reservation is not None:
                if result is not None:
                    self._settle_execution(reservation, result)
                elif request_sent:
                    self._quarantine_lease(reservation, "supervisor_error")
            raise ExecCancelledError(result)
        if result is None:
            return ExecResult(
                termination_reason="supervisor_error",
                error="Supervisor produced no reply",
            )
        return result

    def _result_from_reply(
        self,
        proc: asyncio.subprocess.Process,
        raw: str,
        diagnostic: str,
    ) -> ExecResult:
        if proc.returncode != 0:
            return ExecResult(
                termination_reason="supervisor_error",
                error=diagnostic or f"Supervisor exited {proc.returncode}",
            )
        return self._decode_response(raw)

    def _supervisor_command(self) -> list[str]:
        if self.supervisor_backend == "rust":
            return [self.supervisor_path]
        return [
            sys.executable,
            "-E",
            "-s",
            str(Path(__file__).with_name("exec_worker.py")),
        ]

    @staticmethod
    def _decode_response(raw: str) -> ExecResult:
        reply = _SupervisorReply.model_validate_json(raw)
        return ExecResult(**reply.model_dump())

    @staticmethod
    async def _wait_retained(task: asyncio.Task[Any]) -> bool:
        """Repeated cancellation must not abandon spawn or bounded process teardown."""
        interrupted = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                interrupted = True
            except Exception:
                # Let the caller retrieve and classify the finished task's error
                # instead of replacing the current cancellation with it.
                pass
        return interrupted

    async def _read_response(self, proc: asyncio.subprocess.Process) -> tuple[str, str]:
        assert proc.stdout is not None and proc.stderr is not None
        # JSON may escape each captured byte into six ASCII characters.
        budget = self._limits["output_bytes"] * 12 + 65_536

        async def read(stream: asyncio.StreamReader) -> str:
            data = bytearray()
            while chunk := await stream.read(16_384):
                if len(data) + len(chunk) > budget:
                    raise ValueError("Supervisor response exceeds protocol budget")
                data.extend(chunk)
            return data.decode("utf-8", errors="replace")

        readers = [
            asyncio.create_task(read(proc.stdout)),
            asyncio.create_task(read(proc.stderr)),
        ]
        try:
            out, err = await asyncio.gather(*readers)
            await proc.wait()
            return out, err
        finally:
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    @staticmethod
    async def _close_supervisor(proc: asyncio.subprocess.Process) -> None:
        # EOF also reaches the supervisor when the bot crashes.
        if proc.stdin is not None:
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 8)
        except TimeoutError:
            from nahida_bot.core.exec_process import kill_descendants

            try:
                await asyncio.to_thread(kill_descendants, proc.pid)
            finally:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await asyncio.wait_for(proc.wait(), 3)
