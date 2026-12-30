"""Protocol errors and cancellation at the actual decision/dispatch boundary."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from nahida_bot.agent.context import ContextBuilder, ContextBudget
from nahida_bot.agent.control import NativeCompaction
from nahida_bot.agent.loop import AgentLoop, ToolExecutionResult, ToolExecutor
from nahida_bot.agent.metrics import MetricsCollector
from nahida_bot.agent.orchestration import AgentOrchestrator
from nahida_bot.agent.providers import ProviderResponse, TokenUsage, ToolCall
from nahida_bot.agent.tokenization import CharacterEstimateTokenizer
from nahida_bot.agent.tool_batch import execute_indexed_batch, execute_tool_batch
from nahida_bot.agent.turn_budget import CompactionGuard
from nahida_bot.core.task_runtime.native_lane import NativeSessionLane, TurnVerdict
from nahida_bot.core.task_runtime.slices import SessionLane, WorkItem
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.coordination import CoordinationStore
from nahida_bot.db.repositories.sqlite_agent_run_repo import SQLiteAgentRunStore
from nahida_bot.scheduler.repository import CronRepository
from tests import test_m6_loop
from tests.test_agent_loop import _BlockingProvider, _QueuedProvider

TOOLS = test_m6_loop.TOOLS
native = test_m6_loop.native


@pytest.fixture(params=["python", "rust"])
def backend(request):
    if request.param == "rust":
        request.getfixturevalue("native")
    return request.param


@pytest.fixture
async def ledger():
    db = DatabaseEngine(":memory:")
    await db.initialize()
    try:
        yield SQLiteAgentRunStore(db)
    finally:
        await db.close()


class Executor(ToolExecutor):
    def __init__(self, on_read=None):
        self.calls = []
        self.on_read = on_read

    def parallel_safe(self, call):
        return call.name == "read"

    async def execute(self, call):
        self.calls.append(call)
        if self.on_read and call.name == "read":
            await self.on_read()
        return ToolExecutionResult.success(f"result-{call.arguments.get('k')}")


def scenario(backend, store, responses, *, on_read=None):
    model = _QueuedProvider(responses=[*responses, ProviderResponse("unexpected")])
    executor = Executor(on_read)
    gate = SimpleNamespace(enabled=False, authorize_call=AsyncMock())
    metrics = MetricsCollector()
    loop = AgentLoop(
        provider=model,
        context_builder=ContextBuilder(tokenizer=CharacterEstimateTokenizer()),
        tool_executor=executor,
        authorization=gate,
        metrics=metrics,
        run_store=store,
        loop_backend=backend,
    )
    return loop, model, executor, gate.authorize_call, metrics


@pytest.mark.parametrize("sliced", [False, True])
@pytest.mark.parametrize("repeat", ["in_batch", "later", "identical"])
async def test_duplicate_call_ids_fail_before_batch_publication(
    backend, ledger, sliced, repeat
):
    first = ToolCall("dup", "read", {"k": 1})
    repeated = first if repeat == "identical" else ToolCall("dup", "write", {"k": 2})
    # Even a valid write preceding a duplicate in this batch must not run.
    batch = [ToolCall("sibling", "write"), repeated]
    previous = [] if repeat == "in_batch" else [ProviderResponse("", [first])]
    if not previous:
        batch.insert(0, first)
    bad = ProviderResponse("invalid draft", batch, usage=TokenUsage(input_tokens=17))
    loop, model, executor, review, metrics = scenario(backend, ledger, [*previous, bad])
    work = (
        WorkItem(SessionLane(), "owner", ("msg",), asyncio.Event()) if sliced else None
    )
    events = [
        e
        async for e in loop.run_stream(
            user_message="u", system_prompt="s", tools=TOOLS, work=work
        )
    ]
    done = events[-1]
    expected = len(previous)
    assert executor.calls == ([first] if expected else [])
    assert review.await_count == expected
    assert model.calls == expected + 1
    assert [e.type for e in events] == ["tool_start", "tool_end"] * expected + ["done"]
    assert done.terminal_state == "failed" and done.error == "duplicate_tool_call_id"
    assert done.steps == expected + 1 and done.total_usage.input_tokens == 17
    assert all("invalid draft" not in m.content for m in done.ordered_transcript)
    assert len(done.tool_messages) == expected
    assert metrics._traces[0].terminal_outcome.protocol_anomaly == done.error
    assert (await ledger.get_run(done.trace_id))["failure_code"] == done.error
    rows = await ledger.list_events(done.trace_id)
    anomalies = [
        json.loads(row["payload_json"])
        for row in rows
        if row["event_type"] == "provider_anomaly"
    ]
    assert len(anomalies) == 1 and anomalies[0]["anomaly"] == done.error
    assert anomalies[0]["step"] == done.steps
    assert [row["event_type"] for row in rows].count("terminal") == 1
    receipts = await ledger.list_receipts(done.trace_id)
    assert len(receipts) == expected
    if receipts:
        assert receipts[0]["tool_name"] == "read"
        assert json.loads(receipts[0]["evidence_json"])["output_summary"] == "result-1"


@pytest.mark.parametrize(
    "signal", ["work", "work_with_other_event", "external", "shared"]
)
async def test_stop_from_either_source_prevents_authorization_and_pairs_slots(
    backend, ledger, signal
):
    work = WorkItem(SessionLane(), "owner", ("msg",), asyncio.Event())
    external = (
        None
        if signal == "work"
        else work.stop
        if signal == "shared"
        else asyncio.Event()
    )

    async def stop():
        (external if signal == "external" else work.stop).set()

    calls = [ToolCall("a", "read"), ToolCall("b", "write"), ToolCall("c", "read")]
    loop, model, executor, review, _ = scenario(
        backend, ledger, [ProviderResponse("", calls)], on_read=stop
    )
    async with asyncio.timeout(3):
        events = [
            e
            async for e in loop.run_stream(
                user_message="u",
                system_prompt="s",
                tools=TOOLS,
                work=work,
                stop_event=external,
            )
        ]
    assert [a.args[0] for a in review.await_args_list] == ["read"]
    assert executor.calls == [calls[0]] and model.calls == 1
    assert [event.type for event in events] == ["tool_start", "tool_end", "done"]
    done = events[-1]
    assert done.terminal_state == "cancelled" and done.steps == 1
    assert [m.metadata["tool_call_id"] for m in done.tool_messages] == ["a", "b", "c"]
    receipts = await ledger.list_receipts(done.trace_id)
    assert {r["call_id"]: r["status"] for r in receipts} == {
        "a": "ok",
        "b": "cancelled",
        "c": "cancelled",
    }
    assert all(
        json.loads(r["evidence_json"])["attempt"] == 0
        for r in receipts
        if r["call_id"] != "a"
    )


async def test_stop_during_begin_write_rechecks_before_risk_review(
    backend, ledger, monkeypatch
):
    work = WorkItem(SessionLane(), "owner", ("msg",), asyncio.Event())
    append = ledger.append_event

    async def stop_after_begin(*args, **kwargs):
        await append(*args, **kwargs)
        if kwargs["event_type"] == "tool_call":
            work.stop.set()

    monkeypatch.setattr(ledger, "append_event", stop_after_begin)
    loop, model, executor, review, _ = scenario(
        backend, ledger, [ProviderResponse("", [ToolCall("a", "write")])]
    )
    events = [
        e
        async for e in loop.run_stream(
            user_message="u", system_prompt="s", tools=TOOLS, work=work
        )
    ]
    review.assert_not_awaited()
    assert not executor.calls and model.calls == 1
    done = events[-1]
    assert done.terminal_state == "cancelled"
    (receipt,) = await ledger.list_receipts(done.trace_id)
    assert (
        receipt["status"] == "cancelled"
        and json.loads(receipt["evidence_json"])["attempt"] == 0
    )


@pytest.mark.parametrize("distinct", [False, True])
async def test_work_stop_interrupts_inflight_reader_without_a_shared_event(
    backend, ledger, distinct
):
    work = WorkItem(SessionLane(), "owner", ("msg",), asyncio.Event())
    started = asyncio.Event()
    released = asyncio.Event()

    async def read():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    calls = [ToolCall("a", "read"), ToolCall("b", "write")]
    loop, model, executor, review, _ = scenario(
        backend, ledger, [ProviderResponse("", calls)], on_read=read
    )

    async def collect():
        return [
            e
            async for e in loop.run_stream(
                user_message="u",
                system_prompt="s",
                tools=TOOLS,
                work=work,
                stop_event=asyncio.Event() if distinct else None,
            )
        ]

    async with asyncio.timeout(3):
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(collect())
            await started.wait()
            work.stop.set()
    assert released.is_set() and review.await_count == model.calls == 1
    assert executor.calls == calls[:1]
    assert task.result()[-1].terminal_state == "cancelled"


@pytest.mark.parametrize(
    "factory",
    [
        lambda: AgentOrchestrator(
            executor=Mock(), task_store=Mock(), loop_backend="bogus"
        ),
        lambda: CronRepository(Mock(), loop_backend="bogus"),
    ],
)
def test_invalid_backend_is_never_silently_accepted(factory):
    with pytest.raises(ValueError, match="backend"):
        factory()


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_savings_cannot_accept_a_summary(native, bad):
    budget = ContextBudget(compaction_min_savings=bad)
    run = native.AgentRun(2, False, 0, 0)
    run.advance(False)
    for guard in (CompactionGuard(), NativeCompaction(run)):
        assert guard.begin(1, budget)
        assert not guard.evaluate(100, 99, budget)
        assert guard.stopped == "invalid_min_savings"


@pytest.mark.parametrize("limit", [0, -1])
async def test_invalid_concurrency_cannot_dispatch(backend, request, limit):
    execute = AsyncMock()
    run = (
        request.getfixturevalue("native").AgentRun(2, False, 0, 0)
        if backend == "rust"
        else None
    )
    with pytest.raises(ValueError, match="positive"):
        await execute_tool_batch(
            [ToolCall("id", "read")],
            execute=execute,
            parallel_safe=lambda _: True,
            limit=limit,
            native_run=run,
        )
    execute.assert_not_awaited()


async def test_final_segment_also_requires_receipts(native):
    run = native.AgentRun(2, False, 0, 0)
    run.advance(False)
    run.respond(["a"])
    run.advance(False)
    execute = AsyncMock(return_value="no receipt")
    with pytest.raises(RuntimeError, match="missing receipts"):
        await execute_tool_batch(
            [ToolCall("a", "read")],
            execute=execute,
            parallel_safe=lambda _: True,
            limit=4,
            native_run=run,
            step=1,
        )
    execute.assert_awaited_once()
    with pytest.raises(RuntimeError):
        run.advance(False)


@pytest.mark.parametrize("reads", [1, 5])
async def test_stop_returns_only_cleanup_slots(backend, request, reads):
    calls = [ToolCall(f"read-{i}", "read") for i in range(reads)] + [
        ToolCall("b", "write"),
        ToolCall("c", "read"),
    ]
    run = None
    ids = [c.call_id for c in calls]
    if backend == "rust":
        run = request.getfixturevalue("native").AgentRun(2, False, 0, 1)
        run.advance(False)
        run.respond(ids)
        run.advance(False)
    stop = asyncio.Event()
    granted, cancelled = [], []

    async def execute(index, call):
        granted.append(index)
        if run is not None:
            run.receipt(1, index, call.call_id)
        stop.set()
        return "ok"

    async def cancel(index, call):
        if run is not None and index >= reads:
            with pytest.raises(RuntimeError):
                run.retry_tool(1, index, 1)
        cancelled.append(index)
        return "cancelled"

    assert await execute_indexed_batch(
        calls,
        execute=execute,
        parallel_safe=lambda call: call.name == "read",
        cancel_unstarted=cancel,
        stop=stop,
        limit=2,
        native_run=run,
        step=1,
    ) == ["ok"] + ["cancelled"] * (len(calls) - 1)
    assert granted == [0] and cancelled == list(range(1, len(calls)))
    if run is not None:
        run.accept(1, ids)
        assert run.advance(False) == "terminal"
        assert run.terminal() == ("cancelled", "cancelled")


@pytest.mark.parametrize("source", ["work", "request"])
async def test_either_stop_interrupts_the_model(backend, source):
    provider = _BlockingProvider()
    loop = AgentLoop(
        provider=provider,
        context_builder=ContextBuilder(tokenizer=CharacterEstimateTokenizer()),
        loop_backend=backend,
    )
    work = WorkItem(SessionLane(), "owner", ("m",), asyncio.Event())
    external = asyncio.Event()

    async def collect():
        return [
            e
            async for e in loop.run_stream(
                user_message="u", system_prompt="s", work=work, stop_event=external
            )
        ]

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(collect())
        await provider.chat_started.wait()
        (work.stop if source == "work" else external).set()
    assert provider.cancelled and not provider.completed
    (done,) = task.result()
    assert done.terminal_state == "cancelled" and done.steps == 0
    assert not work.lane.queued


@asynccontextmanager
async def drive(work, verdict):
    if isinstance(work.lane, NativeSessionLane):
        async with work.lane.drive(work, whole=False, verdict=verdict):
            yield
    else:
        yield


@pytest.mark.parametrize("rust_lane", [False, True])
async def test_external_stop_wakes_queued_slice_before_holder_exits(
    backend, ledger, rust_lane, request
):
    if rust_lane:
        request.getfixturevalue("native")
    lane = (
        NativeSessionLane("key", CoordinationStore(ledger._engine), 10, set())
        if rust_lane
        else SessionLane()
    )
    work = WorkItem(lane, "owner", ("m",), asyncio.Event())
    holder = WorkItem(lane, "other", ("other",), asyncio.Event())
    external = asyncio.Event()
    loop, model, _, _, _ = scenario(backend, ledger, [])

    async def collect():
        async with drive(work, TurnVerdict(status="cancelled")):
            return [
                e
                async for e in loop.run_stream(
                    user_message="u", system_prompt="s", work=work, stop_event=external
                )
            ]

    async with (
        asyncio.timeout(3),
        drive(holder, TurnVerdict(status="succeeded")),
        lane.decision(holder),
    ):
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(collect())
            while not lane.queued:
                await asyncio.sleep(0.001)
            external.set()
        assert not lane.queued and model.calls == 0
        assert task.result()[-1].terminal_state == "cancelled"


async def test_revision_during_m4_commit_discards_unissued_ids_and_lane_recovers(
    backend,
    native,
    ledger,
    monkeypatch,
):
    store = CoordinationStore(ledger._engine)
    lane = NativeSessionLane("key", store, 10, set())
    work = WorkItem(lane, "owner", ("one",), asyncio.Event())
    original = store.commit_decision

    async def edit(**kwargs):
        assert work.amend("new request")
        monkeypatch.setattr(store, "commit_decision", original)
        return await original(**kwargs)

    monkeypatch.setattr(store, "commit_decision", edit)
    proposal = ProviderResponse("", [ToolCall("x", "write", {"k": 0})])
    valid = ProviderResponse("", [ToolCall("x", "read", {"k": 1})])
    loop, model, executor, review, _ = scenario(
        backend, ledger, [proposal, valid, proposal]
    )
    async with asyncio.timeout(3), drive(work, TurnVerdict(status="failed")):
        events = [
            e
            async for e in loop.run_stream(
                user_message="u", system_prompt="s", work=work, tools=TOOLS
            )
        ]
    assert executor.calls == valid.tool_calls and review.await_count == 1
    assert events[-1].error == "duplicate_tool_call_id" and model.calls == 3
    assert not lane._drivers and not lane.queued
    # A different run in the same lane can legitimately use this ID again.
    model.responses = [valid, ProviderResponse("ok")]
    next_work = WorkItem(lane, "other", ("two",), asyncio.Event())
    async with asyncio.timeout(3), drive(next_work, TurnVerdict(status="succeeded")):
        events = [
            e
            async for e in loop.run_stream(
                user_message="new", system_prompt="s", work=next_work, tools=TOOLS
            )
        ]
    assert events[-1].terminal_state == "completed" and model.calls == 5
    assert executor.calls == valid.tool_calls * 2
    assert not lane._drivers and not lane.queued
