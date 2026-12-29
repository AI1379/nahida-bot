"""Execution evidence independent of the lifetime of the awaiting task."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum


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
    if returncode != 0 and reason in {
        "exit_error",
        "timeout",
        "memory_limit_exceeded",
        "process_limit_exceeded",
        "host_memory_pressure",
    }:
        return ExecOutcome.FAILED
    return ExecOutcome.INDETERMINATE


class ExecCommandError(RuntimeError):
    """A command failure the tool adapter must not classify as success."""

    def __init__(
        self, code: str, message: str, *, result: ExecResult | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.proven_unstarted = bool(
            result is not None
            and result.started is False
            and result.returncode is None
            and result.cleanup_succeeded is not False
            and result.outcome in (ExecOutcome.DEFERRED, ExecOutcome.REJECTED)
        )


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

    # Native replies have already been classified by the Rust state machine.
    classification: ExecOutcome | None = field(default=None, repr=False, compare=False)

    @property
    def outcome(self) -> ExecOutcome:
        return self.classification or classify_execution(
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


class ExecProof(StrEnum):
    LOCAL = "local"
    DISPATCHED = "dispatched"
    NOT_STARTED = "not_started"
    STARTED = "started"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ExecSnapshot:
    proof: ExecProof = ExecProof.LOCAL
    result: ExecResult | None = None

    @property
    def may_have_run(self) -> bool:
        return self.proof not in {ExecProof.LOCAL, ExecProof.NOT_STARTED}


class ExecAttempt:
    """Single-writer evidence. An observer may still read it after cancellation."""

    def __init__(self) -> None:
        self._snapshot = ExecSnapshot()
        self._native_dispatched: Callable[[], bool] | None = None
        self._used = False

    def begin(self) -> None:
        if self._used:
            raise RuntimeError("An execution attempt cannot be submitted twice")
        self._used = True

    def snapshot(self) -> ExecSnapshot:
        if self._native_dispatched is not None and self._native_dispatched():
            return ExecSnapshot(ExecProof.DISPATCHED)
        return self._snapshot

    def observe_dispatch(self, dispatched: Callable[[], bool]) -> None:
        self._native_dispatched = dispatched

    def dispatch(self) -> None:
        if self._snapshot.proof != ExecProof.LOCAL or self._snapshot.result is not None:
            raise RuntimeError("An execution attempt cannot be dispatched twice")
        self._snapshot = ExecSnapshot(ExecProof.DISPATCHED)

    def finish(self, result: ExecResult, *, proof: ExecProof | None = None) -> None:
        if self._snapshot.result is not None:
            raise RuntimeError("An execution attempt cannot be settled twice")
        if proof is None:
            if result.outcome is ExecOutcome.SUCCEEDED:
                proof = ExecProof.SUCCEEDED
            elif result.outcome is ExecOutcome.FAILED:
                proof = ExecProof.FAILED
            elif result.started is True:
                proof = ExecProof.STARTED
            elif self._snapshot.proof is ExecProof.LOCAL:
                proof = ExecProof.LOCAL
            elif (
                result.started is False
                and result.returncode is None
                and result.cleanup_succeeded is True
                and result.termination_reason
                in {"host_memory_pressure", "spawn_error", "parent_disconnected"}
            ):
                proof = ExecProof.NOT_STARTED
            else:
                proof = ExecProof.DISPATCHED
        self._native_dispatched = None
        self._snapshot = ExecSnapshot(proof, result)
