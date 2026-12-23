"""Policy for one claimed occurrence. No exception attributes, I/O or timers."""

from dataclasses import dataclass, field
from enum import Enum, auto

from nahida_bot.core.exec_state import ExecAttempt, ExecOutcome, ExecProof


class Action(Enum):
    COMPLETE = auto()
    DEFER = auto()
    BLOCK = auto()
    FAIL_BEFORE_START = auto()
    FALLBACK_ONCE = auto()
    REVIEW = auto()


class Stop(Enum):
    NONE = auto()
    CANCEL = auto()
    JOB_DEADLINE = auto()


def decide_script(
    proof: ExecProof,
    *,
    cleanup_confirmed: bool,
    refusal: ExecOutcome | None,
    stop: Stop,
    fallback_allowed: bool,
) -> Action:
    if proof is not ExecProof.LOCAL and not cleanup_confirmed:
        return Action.REVIEW
    match proof:
        case ExecProof.SUCCEEDED:
            return Action.COMPLETE
        case ExecProof.FAILED:
            if stop is Stop.NONE and fallback_allowed:
                return Action.FALLBACK_ONCE
        case ExecProof.LOCAL | ExecProof.NOT_STARTED:
            if refusal is ExecOutcome.REJECTED:
                return Action.BLOCK
            if refusal is ExecOutcome.DEFERRED:
                return Action.DEFER
            if refusal is None:
                if stop is Stop.CANCEL:
                    return Action.DEFER
                if stop is Stop.JOB_DEADLINE:
                    return Action.FAIL_BEFORE_START
    return Action.REVIEW


@dataclass(slots=True)
class FireContext:
    attempt: ExecAttempt = field(default_factory=ExecAttempt)
    fallback: bool = False

    def interrupted(self, stop: Stop) -> Action:
        if self.fallback:
            return Action.REVIEW
        snapshot = self.attempt.snapshot()
        result = snapshot.result
        refusal = None
        if result and result.termination_reason != "parent_disconnected":
            refusal = result.outcome
        return decide_script(
            snapshot.proof,
            cleanup_confirmed=result is not None and result.cleanup_succeeded is True,
            refusal=refusal,
            stop=stop,
            fallback_allowed=False,
        )
