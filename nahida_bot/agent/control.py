"""One state owner per AgentLoop run, shared by sliced and whole-turn drivers."""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from nahida_bot.agent.context import ContextBudget

AGENT_API_VERSION = 2
DUPLICATE_CALL_ID = "duplicate_tool_call_id"


def compatible_agent_module(module: ModuleType) -> bool:
    return (
        getattr(module, "AGENT_API_VERSION", None) == AGENT_API_VERSION
        and all(
            callable(getattr(module, name, None))
            for name in ("AgentRun", "BackgroundQueue", "ClaimPlan")
        )
        and all(
            callable(getattr(module.BackgroundQueue, name, None))
            for name in ("submit", "release", "status")
        )
        and callable(getattr(module.ClaimPlan, "select", None))
        and hasattr(module.ClaimPlan, "scan_limit")
        and all(
            hasattr(module.AgentRun, name) for name in ("step", "attempts", "stopped")
        )
        and all(
            callable(getattr(module.AgentRun, name, None))
            for name in (
                "advance",
                "retry_model",
                "retry_tool",
                "respond",
                "accept",
                "replan",
                "interrupt",
                "terminal",
                "plan",
                "segment",
                "receipt",
                "cancelled_receipt",
                "begin_compaction",
                "evaluate_compaction",
                "summary_failed",
            )
        )
    )


def require_agent_native() -> ModuleType:
    try:
        module = importlib.import_module("nahida_exec_native")
    except ImportError as exc:
        raise RuntimeError("Rust agent loop requires the M6 native module") from exc
    if not compatible_agent_module(module):
        raise RuntimeError("Incompatible M6 agent API, rebuild the host or wheel")
    return module


def resolve_agent_native(backend: str) -> ModuleType | None:
    """Resolve once at construction. A typo must not change who owns a run."""
    if backend == "python":
        return None
    if backend == "rust":
        return require_agent_native()
    raise ValueError("Unknown agent loop backend")


class Control(Protocol):
    @property
    def step(self) -> int: ...
    def advance(self, stop: bool, /) -> str: ...
    def replan(self, handoff: bool, /) -> None: ...
    def respond(self, ids: list[str], /) -> bool: ...
    def accept(self, step: int, ids: list[str], /) -> None: ...
    def interrupt(self, provider_error: bool, /) -> None: ...
    def terminal(self) -> tuple[str, str]: ...


class PythonRun:
    """M5 reference semantics, also usable without an installed native module."""

    def __init__(self, limit: int, route_first: bool) -> None:
        self.step = 0
        self._limit = limit
        self._route = route_first
        self._completed_calls: set[str] = set()
        self._pending: list[str] | None = None
        self._action = "ready"
        self._verdict: tuple[str, str] | None = None

    def advance(self, stop: bool) -> str:
        if self._action != "ready":
            raise RuntimeError("Agent already has an outstanding action")
        if self._pending is not None:
            self._action = "tools"
        elif stop:
            self.interrupt(False)
        elif self.step >= self._limit:
            self._verdict = ("incomplete", "max_steps_reached")
            self._action = "terminal"
        else:
            self.step += 1
            self._action = "route" if self._route else "model"
            self._route = False
        return self._action

    def replan(self, handoff: bool) -> None:
        if not handoff and self._action == "ready" and self._pending is not None:
            # A revision superseded this proposal during the M4 commit.
            self._pending = None
            return
        if self._action not in ("route", "model") or (
            handoff and self._action != "route"
        ):
            raise RuntimeError("Invalid agent handoff")
        if handoff:
            self.step -= 1
        self._action = "ready"

    def respond(self, ids: list[str]) -> bool:
        if self._action not in ("route", "model"):
            raise RuntimeError("Unexpected model response")
        if ids:
            if len(set(ids)) != len(ids) or not self._completed_calls.isdisjoint(ids):
                raise ValueError(DUPLICATE_CALL_ID)
            self._pending = list(ids)
            self._action = "ready"
            return True
        self._verdict = (
            "completed",
            "tool_calls_completed" if self._completed_calls else "no_tool_calls",
        )
        self._action = "terminal"
        return False

    def accept(self, step: int, ids: list[str]) -> None:
        if self._action != "tools" or step != self.step or ids != self._pending:
            raise RuntimeError("Tool completion belongs to another batch")
        self._pending = None
        self._completed_calls.update(ids)
        self._action = "ready"

    def interrupt(self, provider_error: bool) -> None:
        if self._verdict:
            raise RuntimeError("Terminal outcome already decided")
        if provider_error:
            self._verdict = ("failed", "provider_error")
        else:
            if self._action in ("route", "model") or (
                self._action == "ready" and self._pending is not None
            ):
                self.step -= 1
            self._verdict = ("cancelled", "cancelled")
        self._action = "terminal"

    def terminal(self) -> tuple[str, str]:
        if self._verdict is None:
            raise RuntimeError("Agent has no terminal verdict")
        return self._verdict


class NativeCompaction:
    """Send numeric costs to the run. Prompt text stays with the provider."""

    def __init__(self, control: Any) -> None:
        self._run = control

    @property
    def stopped(self) -> str:
        return self._run.stopped

    @property
    def attempts(self) -> int:
        return self._run.attempts

    def begin(self, step: int, budget: ContextBudget) -> bool:
        return self._run.begin_compaction(
            budget.compaction_max_per_run, budget.compaction_cooldown_steps
        )

    def summary_failed(self) -> None:
        self._run.summary_failed()

    def evaluate(self, before: int, after: int, budget: ContextBudget) -> bool:
        return self._run.evaluate_compaction(
            before,
            after,
            budget.tool_tokens,
            budget.soft_token_limit,
            budget.compaction_min_savings,
        )
