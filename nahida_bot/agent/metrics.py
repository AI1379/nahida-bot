"""Minimal observability metrics for the agent loop.

Tracks provider latency, tool call success rates, context pruning, and
per-run trace linkage.  All accumulators are simple integer / float counters
safe for single-threaded async code.  A :class:`Trace` is created per
``AgentLoop.run`` invocation and carries a ``trace_id`` that links every
recorded event back to that invocation.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field

from nahida_bot.core.performance.events import observe, trace_scope


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class ProviderCallRecord:
    """Snapshot of a single provider call."""

    trace_id: str
    step: int
    latency_seconds: float
    error_code: str | None = None
    retryable: bool = False


@dataclass(slots=True, frozen=True)
class ToolCallRecord:
    """Snapshot of a single tool execution."""

    trace_id: str
    step: int
    tool_name: str
    latency_seconds: float
    success: bool = True
    error_code: str | None = None
    retryable: bool = False


@dataclass(slots=True, frozen=True)
class ContextPruneRecord:
    """Snapshot of a context window pruning event."""

    trace_id: str
    step: int
    original_count: int
    pruned_count: int


@dataclass(slots=True, frozen=True)
class MediaResolveRecord:
    """Snapshot of a media resolution event."""

    trace_id: str
    media_id: str
    source: str  # "url" | "path" | "cache_hit" | "description_only"
    latency_seconds: float
    fallback_used: bool = False


@dataclass(slots=True, frozen=True)
class ImageFallbackRecord:
    """Snapshot of a fallback vision call."""

    trace_id: str
    step: int
    provider_id: str
    model: str
    latency_seconds: float
    success: bool = True


@dataclass(slots=True, frozen=True)
class CacheUsageRecord:
    """Snapshot of prompt cache usage from a provider response."""

    trace_id: str
    step: int
    cached_tokens: int
    total_input_tokens: int


@dataclass(slots=True, frozen=True)
class TerminalOutcomeRecord:
    """Snapshot of how a single agent loop run terminated.

    Phase 0 of the agent-loop repair only *records* terminal outcomes for
    observability; it does not change the public ``LoopEvent`` / ``AgentRunResult``
    types or any user-facing behaviour. ``terminal_state`` classifies the exit
    path (completed / incomplete / failed / cancelled) and ``reason`` gives the
    finer cause (e.g. ``no_tool_calls``, ``max_steps_reached``).
    """

    trace_id: str
    step: int
    terminal_state: str
    reason: str
    finish_reason: str = ""
    tool_call_count: int = 0
    protocol_anomaly: str = ""


# ---------------------------------------------------------------------------
# Trace – one per AgentLoop.run() invocation
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Trace:
    """Accumulator for a single agent loop run."""

    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    # On Windows CPython 3.12 monotonic() can quantize 15 ms of work to zero.
    started_at: float = field(default_factory=time.perf_counter)

    provider_calls: list[ProviderCallRecord] = field(default_factory=list)
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    context_prunes: list[ContextPruneRecord] = field(default_factory=list)
    media_resolves: list[MediaResolveRecord] = field(default_factory=list)
    image_fallbacks: list[ImageFallbackRecord] = field(default_factory=list)
    cache_usage: list[CacheUsageRecord] = field(default_factory=list)
    # Single terminal outcome per run; None until the run records one.
    terminal_outcome: TerminalOutcomeRecord | None = None
    ended_at: float | None = field(default=None, init=False)

    @property
    def total_duration_seconds(self) -> float:
        end = self.ended_at if self.ended_at is not None else time.perf_counter()
        return end - self.started_at

    def observe(self, metric: str, seconds: float, *, failed: bool) -> None:
        # A terminal record can originate outside the task that ran the step.
        with trace_scope(self.trace_id):
            observe(metric, seconds * 1000, failed=failed)


# ---------------------------------------------------------------------------
# MetricsCollector – application-wide accumulator
# ---------------------------------------------------------------------------


class MetricsCollector:
    """Collects and aggregates metrics across agent loop runs.

    Args:
        max_traces: Maximum number of completed traces to retain.
            Oldest traces are evicted when the limit is exceeded.
            Defaults to 100. Set to 0 for unlimited growth.
    """

    def __init__(self, *, max_traces: int = 100) -> None:
        self._max_traces = max_traces
        self._traces: list[Trace] = []
        # Application-wide labeled counters for terminal outcomes and protocol
        # anomalies. Keyed by (terminal_state, reason). These persist across
        # trace eviction so long-run totals stay queryable.
        self._terminal_counters: dict[tuple[str, str], int] = {}
        self._protocol_anomaly_total: int = 0

    def new_trace(self) -> Trace:
        trace = Trace()
        self._traces.append(trace)
        if self._max_traces > 0 and len(self._traces) > self._max_traces:
            self._traces = self._traces[-self._max_traces :]
        return trace

    # -- record helpers (called by AgentLoop) -----------------------------

    def record_provider_call(
        self,
        trace: Trace,
        *,
        step: int,
        latency_seconds: float,
        error_code: str | None = None,
        retryable: bool = False,
    ) -> None:
        trace.provider_calls.append(
            ProviderCallRecord(
                trace_id=trace.trace_id,
                step=step,
                latency_seconds=latency_seconds,
                error_code=error_code,
                retryable=retryable,
            )
        )
        trace.observe("provider_ms", latency_seconds, failed=error_code is not None)

    def record_tool_call(
        self,
        trace: Trace,
        *,
        step: int,
        tool_name: str,
        latency_seconds: float,
        success: bool = True,
        error_code: str | None = None,
        retryable: bool = False,
    ) -> None:
        trace.tool_calls.append(
            ToolCallRecord(
                trace_id=trace.trace_id,
                step=step,
                tool_name=tool_name,
                latency_seconds=latency_seconds,
                success=success,
                error_code=error_code,
                retryable=retryable,
            )
        )
        trace.observe("tool_ms", latency_seconds, failed=not success)

    def record_context_prune(
        self,
        trace: Trace,
        *,
        step: int,
        original_count: int,
        pruned_count: int,
    ) -> None:
        trace.context_prunes.append(
            ContextPruneRecord(
                trace_id=trace.trace_id,
                step=step,
                original_count=original_count,
                pruned_count=pruned_count,
            )
        )

    def record_media_resolve(
        self,
        trace: Trace,
        *,
        media_id: str,
        source: str,
        latency_seconds: float,
        fallback_used: bool = False,
    ) -> None:
        trace.media_resolves.append(
            MediaResolveRecord(
                trace_id=trace.trace_id,
                media_id=media_id,
                source=source,
                latency_seconds=latency_seconds,
                fallback_used=fallback_used,
            )
        )

    def record_image_fallback(
        self,
        trace: Trace,
        *,
        step: int,
        provider_id: str,
        model: str,
        latency_seconds: float,
        success: bool = True,
    ) -> None:
        trace.image_fallbacks.append(
            ImageFallbackRecord(
                trace_id=trace.trace_id,
                step=step,
                provider_id=provider_id,
                model=model,
                latency_seconds=latency_seconds,
                success=success,
            )
        )

    def record_cache_usage(
        self,
        trace: Trace,
        *,
        step: int,
        cached_tokens: int,
        total_input_tokens: int,
    ) -> None:
        trace.cache_usage.append(
            CacheUsageRecord(
                trace_id=trace.trace_id,
                step=step,
                cached_tokens=cached_tokens,
                total_input_tokens=total_input_tokens,
            )
        )

    def record_terminal_outcome(
        self,
        trace: Trace,
        *,
        step: int,
        terminal_state: str,
        reason: str,
        finish_reason: str = "",
        tool_call_count: int = 0,
        protocol_anomaly: str = "",
    ) -> None:
        """Record how a run terminated and bump application-wide counters.

        Called once per run on every exit path. Pure telemetry in Phase 0: it
        does not influence the loop's emitted events or returned result.
        """
        if trace.terminal_outcome is not None:
            return
        trace.ended_at = time.perf_counter()
        record = TerminalOutcomeRecord(
            trace_id=trace.trace_id,
            step=step,
            terminal_state=terminal_state,
            reason=reason,
            finish_reason=finish_reason,
            tool_call_count=tool_call_count,
            protocol_anomaly=protocol_anomaly,
        )
        trace.terminal_outcome = record
        key = (terminal_state, reason)
        self._terminal_counters[key] = self._terminal_counters.get(key, 0) + 1
        if protocol_anomaly:
            self._protocol_anomaly_total += 1
        trace.observe(
            "agent_ms",
            trace.total_duration_seconds,
            failed=terminal_state != "completed",
        )

    # -- aggregate queries ------------------------------------------------

    @property
    def trace_count(self) -> int:
        return len(self._traces)

    def provider_latency_stats(self) -> dict[str, float]:
        """Return (count, total, min, max, avg) for provider call latency."""
        latencies = [
            rec.latency_seconds
            for trace in self._traces
            for rec in trace.provider_calls
        ]
        return self._compute_stats(latencies)

    def tool_success_rate(self) -> float:
        """Return fraction of tool calls that succeeded (0.0 – 1.0)."""
        total = sum(len(t.tool_calls) for t in self._traces)
        if total == 0:
            return 1.0
        succeeded = sum(1 for t in self._traces for rec in t.tool_calls if rec.success)
        return succeeded / total

    def provider_error_rate(self) -> float:
        """Return fraction of provider calls that errored (0.0 – 1.0)."""
        total = sum(len(t.provider_calls) for t in self._traces)
        if total == 0:
            return 0.0
        errored = sum(
            1 for t in self._traces for rec in t.provider_calls if rec.error_code
        )
        return errored / total

    def media_resolve_stats(self) -> dict[str, float]:
        """Return aggregate stats for media resolution events."""
        sources = [
            (rec.source, rec.latency_seconds)
            for trace in self._traces
            for rec in trace.media_resolves
        ]
        if not sources:
            return {"count": 0.0, "cache_hit_rate": 0.0, "avg_latency": 0.0}
        cache_hits = sum(1 for src, _ in sources if src == "cache_hit")
        latencies = [lat for _, lat in sources]
        return {
            "count": float(len(sources)),
            "cache_hit_rate": cache_hits / len(sources),
            "avg_latency": sum(latencies) / len(latencies),
        }

    def cache_hit_rate(self) -> float:
        """Return overall cache hit rate across all traces."""
        total = sum(len(t.cache_usage) for t in self._traces)
        if total == 0:
            return 0.0
        cached = sum(rec.cached_tokens for t in self._traces for rec in t.cache_usage)
        total_input = sum(
            rec.total_input_tokens for t in self._traces for rec in t.cache_usage
        )
        return cached / total_input if total_input > 0 else 0.0

    def terminal_outcome_counts(self) -> dict[str, int]:
        """Return terminal-outcome counts keyed by ``"state:reason"``.

        Captures the #21 signal surface: e.g. ``"completed:no_tool_calls"`` is
        the pool of runs that ended without any tool call (the candidate set
        for unverified-completion), regardless of whether that is currently
        treated as success.
        """
        return {
            f"{state}:{reason}": count
            for (state, reason), count in self._terminal_counters.items()
        }

    def protocol_anomaly_total(self) -> int:
        """Return total runs that hit a provider tool-protocol anomaly."""
        return self._protocol_anomaly_total

    @staticmethod
    def _compute_stats(values: list[float]) -> dict[str, float]:
        if not values:
            return {"count": 0.0, "total": 0.0, "min": 0.0, "max": 0.0, "avg": 0.0}
        return {
            "count": float(len(values)),
            "total": sum(values),
            "min": min(values),
            "max": max(values),
            "avg": sum(values) / len(values),
        }
