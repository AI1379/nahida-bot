"""Budget state scoped to one agent run and its fixed provider/tool set."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nahida_bot.agent.context import ContextBudget, ContextMessage
    from nahida_bot.agent.providers import TokenUsage


@dataclass(frozen=True, slots=True)
class InputMeasurement:
    messages: list[ContextMessage]
    estimated: int
    actual: int

    @classmethod
    def capture(
        cls,
        messages: list[ContextMessage],
        estimated: int,
        usage: TokenUsage | None,
        api_family: str,
    ) -> InputMeasurement | None:
        if usage is None:
            return None
        # Anthropic reports separate uncached, cache-read and cache-fill inputs.
        # OpenAI-compatible prompt_tokens already includes cache hits. Output
        # (including any replayed reasoning) is charged by the new suffix.
        values = [usage.input_tokens]
        if api_family == "anthropic-messages":
            values.extend([usage.cached_tokens, usage.cache_creation_tokens])
        if any(type(x) is not int or x < 0 for x in values) or not sum(values):
            return None
        return cls(list(messages), estimated, sum(values))

    def correction(self, candidate: list[ContextMessage]) -> int:
        # A changed prefix, sliding window or summary invalidates the anchor.
        if candidate[: len(self.messages)] != self.messages:
            return 0
        return self.actual - self.estimated


@dataclass(slots=True)
class CompactionGuard:
    """Limit model work even when each individual summary looks valid."""

    attempts: int = 0
    last_step: int | None = None
    stopped: str = ""

    def summary_failed(self) -> None:
        self.stopped = "summary_failed"

    def begin(self, step: int, budget: ContextBudget) -> bool:
        if self.stopped:
            return False
        if self.attempts >= budget.compaction_max_per_run:
            self.stopped = "attempt_limit"
        elif (
            self.last_step is not None
            and step - self.last_step <= budget.compaction_cooldown_steps
        ):
            self.stopped = "rapid_refill"
        else:
            self.attempts += 1
            self.last_step = step
            return True
        return False

    def evaluate(self, before: int, after: int, budget: ContextBudget) -> bool:
        """Compare full local estimates on both sides, including fixed tool costs."""
        if not 0 <= budget.compaction_min_savings < 1:
            self.stopped = "invalid_min_savings"
            return False
        if after >= before:
            self.stopped = "no_token_reduction"
            return False
        if after - budget.tool_tokens > budget.soft_token_limit:
            self.stopped = "still_over_budget"
        elif before - after < before * budget.compaction_min_savings:
            self.stopped = "low_savings"
        return True
