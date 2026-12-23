"""Asyncio boundary for the optional application-owned Rust execution pool."""

from __future__ import annotations

import asyncio
import importlib
import json
import math
import sys
from typing import Any

import structlog

from nahida_bot.core.config import ExecutionConfig
from nahida_bot.core.exec_state import ExecAttempt, ExecOutcome, ExecProof, ExecResult
from nahida_bot.core.task_runtime import remaining_seconds

logger = structlog.get_logger(__name__)


class NativeExecRunner:
    """No Python admission queue or worker process is created by this adapter."""

    def __init__(
        self, config: ExecutionConfig, supervisor: list[str], limits: dict[str, Any]
    ) -> None:
        if sys.platform not in {"win32", "linux"}:
            raise RuntimeError(f"Unsupported runner platform: {sys.platform}")
        module = importlib.import_module("nahida_exec_native")
        if module.API_VERSION != 1:
            raise RuntimeError("Incompatible nahida_exec_native API")
        self._runner = module.ExecRunner(
            json.dumps(
                {
                    "supervisor": supervisor,
                    "limits": limits,
                    "startup_bytes": config.startup_memory_mb * 1024 * 1024,
                    "max_concurrency": config.max_concurrency,
                    "max_queued": config.max_queued,
                    "max_queued_per_owner": config.max_queued_per_owner,
                    "queue_timeout_seconds": config.queue_timeout_seconds,
                    "default_timeout_seconds": config.default_timeout_seconds,
                    "max_timeout_seconds": config.max_timeout_seconds,
                }
            )
        )

    @property
    def snapshot(self) -> dict[str, int]:
        return json.loads(self._runner.snapshot)

    def tool_timeout(self, value: float | None) -> float:
        return self._runner.tool_timeout(value)

    def tool_budget(self, value: float | None) -> float:
        return self._runner.tool_budget(value)

    async def close(self) -> None:
        await self._runner.close()

    def _publish(self, attempt: ExecAttempt, future: asyncio.Future[str]) -> ExecResult:
        try:
            report = json.loads(future.result())
            proof = ExecProof(report["proof"])
            reply = report["reply"]
            if reply is None:
                reply = {
                    "termination_reason": report["reason"],
                    "error": report["error"],
                    "started": False if proof is ExecProof.LOCAL else None,
                    "cleanup_succeeded": False if report["quarantine"] else None,
                }
            watch = reply.get("cleanup_watch")
            if watch:
                reply["cleanup_watch"] = [tuple(identity) for identity in watch]
            result = ExecResult(
                **reply,
                queue_wait_seconds=report["queue_wait_seconds"],
                execution_timeout_seconds=report["execution_timeout_seconds"],
                classification=ExecOutcome(report["outcome"]),
            )
            if report["quarantine"]:
                logger.warning(
                    "exec_runner.slot_quarantined",
                    reason=result.termination_reason,
                    can_recheck=bool(watch),
                    admission=self.snapshot,
                )
        except (Exception, asyncio.CancelledError) as exc:
            proof = ExecProof.DISPATCHED
            result = ExecResult(
                termination_reason="supervisor_error",
                error=f"Native execution response unavailable: {type(exc).__name__}",
            )
        attempt.finish(result, proof=proof)
        return result

    async def run(
        self,
        command: str,
        timeout: float,
        cwd: str | None,
        env: dict[str, str] | None,
        owner: str,
        service_class: str,
        attempt: ExecAttempt,
    ) -> ExecResult:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        payload = json.dumps(
            dict(
                command=command,
                cwd=cwd,
                env=env,
                timeout=timeout,
                remaining=remaining_seconds(),
                owner=owner,
                service_class=service_class,
            )
        )
        try:
            cancel, future = self._runner.submit(payload)
        except ValueError:
            # Validation errors happen before queuing or spawning any worker.
            raise
        except Exception:
            # If the bridge itself failed after submit, we cannot rule out a pipe write.
            attempt.dispatch()
            raise
        attempt.observe_dispatch(lambda: cancel.dispatched)
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            cancel.cancel()
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            self._publish(attempt, future)
            raise
        except Exception:
            pass  # Publish a lost receipt, never send the command twice.
        return self._publish(attempt, future)
