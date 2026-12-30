"""Context-local, numeric-only observations. No logging or I/O on the hot path."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar

Sink = Callable[[str, float, bool, str | None], None]
METRICS = frozenset(
    {
        "agent_ms",
        "agent_non_provider_ms",
        "delivery_ms",
        "first_reply_ms",
        "provider_ms",
        "tool_ms",
        "slice_first_ms",
        "slice_resume_ms",
        "exec_queue_ms",
        "exec_ms",
        "db_wait_ms",
        "db_write_ms",
        "http_ms",
        "loop_lag_ms",
    }
)
_sink: ContextVar[Sink | None] = ContextVar("performance_sink", default=None)
_trace: ContextVar[str | None] = ContextVar("performance_trace", default=None)


def background_context() -> Context:
    """Start independent work with just this application's numeric sink."""
    context = Context()
    if (sink := _sink.get()) is not None:
        context.run(_sink.set, sink)
    return context


@contextmanager
def capture(sink: Sink | None) -> Iterator[None]:
    """Install one application's sink for tasks spawned in this scope."""
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)


@contextmanager
def trace_scope(trace_id: str | None) -> Iterator[None]:
    token = _trace.set(trace_id)
    try:
        yield
    finally:
        _trace.reset(token)


def observe(metric: str, value_ms: float, *, failed: bool = False) -> None:
    sink = _sink.get()
    if sink is None:
        return
    try:
        if metric in METRICS and math.isfinite(value_ms) and value_ms >= 0:
            sink(metric, value_ms, failed, _trace.get())
    except Exception:
        # Telemetry must never affect the result of a command or transaction.
        return


@contextmanager
def timed(metric: str) -> Iterator[None]:
    """Measure a single awaited operation, including exceptions and cancellations."""
    if _sink.get() is None:
        yield
        return
    started = time.perf_counter()
    failed = True
    try:
        yield
        failed = False
    finally:
        observe(metric, (time.perf_counter() - started) * 1000, failed=failed)
