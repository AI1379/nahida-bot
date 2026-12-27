"""Offline checks for numeric observations at the real run boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nahida_bot.agent import metrics
from nahida_bot.agent.context import ContextBuilder
from nahida_bot.agent.loop import (
    AgentLoop,
    AgentLoopConfig,
    ToolExecutionResult,
    ToolExecutor,
)
from nahida_bot.agent.metrics import MetricsCollector
from nahida_bot.agent.providers import (
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderResponse,
    ToolCall,
    ToolDefinition,
)
from nahida_bot.core import exec_runner
from nahida_bot.core.exec_runner import ExecResult, ExecRunner
from nahida_bot.core.performance.events import capture, observe, trace_scope
from nahida_bot.core.task_runtime import slices
from nahida_bot.core.task_runtime.slices import SessionLane, WorkItem
from tests.test_agent_loop import (
    _BlockingProvider,
    _QueuedProvider,
    _QueuedToolExecutor,
)


@pytest.fixture
def events():
    rows = []
    with capture(lambda *row: rows.append(row)):
        yield rows


def test_terminal_is_frozen_once_even_after_eviction(events, monkeypatch):
    collector = MetricsCollector(max_traces=1)
    trace = collector.new_trace()
    collector.new_trace()
    now = trace.started_at + 0.25
    monkeypatch.setattr(metrics, "time", SimpleNamespace(perf_counter=lambda: now))
    assert trace.total_duration_seconds == 0.25
    now += 0.5
    collector.record_terminal_outcome(
        trace, step=1, terminal_state="completed", reason="end"
    )
    now += 1000
    collector.record_terminal_outcome(
        trace, step=2, terminal_state="failed", reason="late"
    )
    assert trace.total_duration_seconds == 0.75
    assert collector.terminal_outcome_counts() == {"completed:end": 1}
    assert events == [("agent_ms", 750.0, False, trace.trace_id)]


_TOOLS = [ToolDefinition("private_tool", "description", {"type": "object"})]
_CALL = ProviderResponse("", [ToolCall("private_id", "private_tool")])


async def test_sliced_retries_and_child_exec_share_one_trace(events, monkeypatch):
    collector = MetricsCollector()
    runner = ExecRunner(runner_backend="python", supervisor_backend="python")
    result = ExecResult(returncode=0, started=True, queue_wait_seconds=0.00025)
    monkeypatch.setattr(runner, "_python_run", AsyncMock(return_value=result))
    clock = iter([10.0, 10.125])
    monkeypatch.setattr(exec_runner, "perf_counter", lambda: next(clock))
    grants = iter([0, 0.000125, 1, 1.00025, 2, 2.0005])
    monkeypatch.setattr(slices, "perf_counter", lambda: next(grants))

    class Tools(ToolExecutor):
        calls = 0

        async def execute(self, tool_call):
            self.calls += 1
            if self.calls == 1:
                return ToolExecutionResult.error(
                    code="busy", message="private", retryable=True
                )
            await runner.run("private_command", timeout=1, cwd=None, env=None)
            return ToolExecutionResult.success("private_output")

    loop = AgentLoop(
        provider=_QueuedProvider(
            failures=[ProviderRateLimitError("private_error")],
            responses=[_CALL, ProviderResponse("private_reply")],
        ),
        context_builder=ContextBuilder(),
        metrics=collector,
        tool_executor=Tools(),
        config=AgentLoopConfig(retry_backoff_seconds=0, tool_retry_backoff_seconds=0),
    )
    work = WorkItem(SessionLane(), "private_owner", ("private_id",), asyncio.Event())
    with trace_scope("outer"):
        async for event in loop.run_stream(
            user_message="private_text", system_prompt="sys", work=work, tools=_TOOLS
        ):
            observe("http_ms", 1)
            assert events.pop() == ("http_ms", 1, False, "outer")
    trace = collector._traces[0]
    assert event.trace_id == trace.trace_id and event.terminal_state == "completed"
    assert {row[3] for row in events} == {trace.trace_id}
    assert "private" not in repr(events)
    assert [(key, failed) for key, _, failed, _ in events] == [
        ("slice_first_ms", False),
        ("provider_ms", True),
        ("slice_resume_ms", False),
        ("provider_ms", False),
        ("tool_ms", True),
        ("exec_queue_ms", False),
        ("exec_ms", False),
        ("tool_ms", False),
        ("slice_resume_ms", False),
        ("provider_ms", False),
        ("agent_ms", False),
    ]
    assert [v for k, v, *_ in events if k.startswith("slice_")] == pytest.approx(
        [0.125, 0.25, 0.5]
    )
    assert [v for k, v, *_ in events if k.startswith("exec_")] == [0.25, 125.0]
    assert events[-1][1] == trace.total_duration_seconds * 1000
    assert events[-1][1] >= sum(v for k, v, *_ in events if k == "provider_ms")


@pytest.mark.parametrize("state", ["failed", "incomplete", "cancelled", "unhandled"])
async def test_unsuccessful_agent_outcomes_freeze_before_return(events, state):
    collector = MetricsCollector()
    stop = asyncio.Event()
    if state == "cancelled":
        stop.set()
    provider = _QueuedProvider(responses=[_CALL])
    if state == "failed":
        provider.failures.append(ProviderAuthError())
    loop = AgentLoop(
        provider=provider,
        context_builder=ContextBuilder(),
        metrics=collector,
        tool_executor=_QueuedToolExecutor([ToolExecutionResult.success("ok")])
        if state == "incomplete"
        else None,
        config=AgentLoopConfig(max_steps=1),
    )
    run = loop.run(
        user_message="hi", system_prompt="sys", tools=_TOOLS, stop_event=stop
    )
    if state == "unhandled":
        with pytest.raises(RuntimeError, match="no tool executor"):
            await run
    else:
        assert (await run).terminal_state == state
    trace = collector._traces[0]
    assert trace.ended_at is not None
    assert [row for row in events if row[0] == "agent_ms"] == [
        ("agent_ms", trace.total_duration_seconds * 1000, True, trace.trace_id)
    ]
    if state == "failed":
        assert events[0][0] == "provider_ms" and events[0][2:] == (True, trace.trace_id)


@pytest.mark.parametrize("mode", ["stop", "cancel", "cancel_sliced"])
async def test_inflight_provider_interruption_is_timed_before_agent(events, mode):
    provider = _BlockingProvider()
    collector = MetricsCollector()
    loop = AgentLoop(
        provider=provider, context_builder=ContextBuilder(), metrics=collector
    )
    stop = asyncio.Event()
    work = (
        WorkItem(SessionLane(), "owner", (), stop) if mode == "cancel_sliced" else None
    )

    async def consume():
        return [
            event
            async for event in loop.run_stream(
                user_message="hi", system_prompt="sys", work=work, stop_event=stop
            )
        ]

    async with asyncio.timeout(3):
        task = asyncio.create_task(consume())
        await provider.chat_started.wait()
        if mode == "stop":
            stop.set()
            assert (await task)[-1].terminal_state == "cancelled"
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    trace = collector._traces[0]
    assert provider.cancelled and trace.ended_at is not None
    assert collector.terminal_outcome_counts() == {"cancelled:cancelled": 1}
    assert [
        (k, failed, tid) for k, _, failed, tid in events if not k.startswith("slice_")
    ] == [("provider_ms", True, trace.trace_id), ("agent_ms", True, trace.trace_id)]


async def test_closing_stream_in_other_task_preserves_both_contexts(events):
    collector = MetricsCollector()
    loop = AgentLoop(
        provider=_QueuedProvider(responses=[_CALL]),
        context_builder=ContextBuilder(),
        metrics=collector,
        tool_executor=_QueuedToolExecutor(),
    )
    stream = loop.run_stream(user_message="hi", system_prompt="sys", tools=_TOOLS)

    async def close():
        with trace_scope("closer"):
            await stream.aclose()
            observe("http_ms", 1)

    with trace_scope("consumer"):
        assert (await anext(stream)).type == "tool_start"
        await asyncio.create_task(close())
        observe("http_ms", 1)
    observe("http_ms", 1)
    trace = collector._traces[0]
    assert [row[3] for row in events] == [
        trace.trace_id,
        trace.trace_id,
        "closer",
        "consumer",
        None,
    ]
    assert events[1][0] == "agent_ms" and events[1][2]
    assert collector.terminal_outcome_counts() == {"cancelled:cancelled": 1}


@pytest.mark.parametrize("queued", [True, False])
async def test_exec_failure_distinguishes_queue_and_command(
    events, monkeypatch, queued
):
    runner = ExecRunner(runner_backend="python", supervisor_backend="python")
    result = ExecResult(
        returncode=None if queued else 2,
        termination_reason="queue_timeout" if queued else "exit_error",
        started=not queued,
        queue_wait_seconds=0.01,
    )
    monkeypatch.setattr(runner, "_python_run", AsyncMock(return_value=result))
    assert await runner.run("private_command", timeout=1, cwd=None, env=None) is result
    assert events[0] == ("exec_queue_ms", 10, queued, None)
    assert len(events) == 2 and events[1][0] == "exec_ms" and events[1][2]


async def test_cancel_while_tool_waits_for_exec_observes_each_stage_once(events):
    runner = ExecRunner(max_concurrency=1, min_available_memory_mb=0)
    entered = asyncio.Event()

    class Tools(ToolExecutor):
        async def execute(self, tool_call):
            entered.set()
            await runner.run("never_dispatched", timeout=1, cwd=None, env=None)
            return ToolExecutionResult.success("unreachable")

    collector = MetricsCollector()
    loop = AgentLoop(
        provider=_QueuedProvider(responses=[_CALL]),
        context_builder=ContextBuilder(),
        metrics=collector,
        tool_executor=Tools(),
    )
    async with asyncio.timeout(3), runner._pool.slot("holder", "interactive", 1):
        task = asyncio.create_task(
            loop.run(user_message="hi", system_prompt="sys", tools=_TOOLS)
        )
        await entered.wait()
        assert runner.admission.snapshot["queued"] == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runner.admission.snapshot["queued"] == 0
    assert [(key, failed) for key, _, failed, _ in events] == [
        ("provider_ms", False),
        ("exec_queue_ms", True),
        ("exec_ms", True),
        ("tool_ms", True),
        ("agent_ms", True),
    ]
    assert {row[3] for row in events} == {collector._traces[0].trace_id}


async def test_native_cancellation_uses_published_receipt(events, monkeypatch):
    runner = ExecRunner(runner_backend="python", supervisor_backend="python")

    async def cancel(*args):
        attempt = args[-1]
        attempt.finish(ExecResult(started=True, queue_wait_seconds=0.0005))
        raise asyncio.CancelledError

    monkeypatch.setattr(runner, "_native", SimpleNamespace(run=cancel))
    with pytest.raises(asyncio.CancelledError):
        await runner.run("not_a_real_command", timeout=1, cwd=None, env=None)
    assert events[0] == ("exec_queue_ms", 0.5, False, None)
    assert len(events) == 2 and events[1][0] == "exec_ms" and events[1][2]
