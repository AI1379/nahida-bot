"""Deterministic group scheduling tests. A blocked event stands for long I/O."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from nahida_bot.agent.context import ContextBuilder
from nahida_bot.agent.loop import AgentLoop, AgentLoopConfig
from nahida_bot.agent.providers import (
    ChatProvider,
    ProviderResponse,
    ToolCall,
    ProviderRateLimitError,
)
from nahida_bot.core.context import current_session
from nahida_bot.core.router import RouterConfig
from nahida_bot.core.task_runtime.slices import Phase, SessionLane, WorkItem
from nahida_bot.plugins.registry import ToolEntry, ToolRegistry
from nahida_bot.plugins.tool_executor import RegistryToolExecutor
from tests.test_message_router import _MockMemoryStore, _make_router
from tests.test_pending_message_batch import (
    SESSION_ID,
    _message,
    _publish,
    _finish_runs,
)


def item(lane, name, resumed=False, proactive=False):
    return WorkItem(
        lane, name, (name,), asyncio.Event(), proactive, decisions=int(resumed)
    )


async def test_ready_queue_bounded_priority_and_per_actor_rotation():
    lane = SessionLane()
    order = []

    async def run(work):
        async with lane.decision(work) as granted:
            assert granted
            order.append(work.owner)
            await asyncio.sleep(0)

    async with lane.decision(item(lane, "start")):
        tasks = [
            asyncio.create_task(run(work))
            for work in [
                item(lane, "join", proactive=True),
                item(lane, "resume", True),
                item(lane, "a"),
                item(lane, "a"),
                item(lane, "b"),
                item(lane, "c"),
            ]
        ]
        await asyncio.sleep(0)
        assert lane.queued == 6
    await asyncio.gather(*tasks)
    assert order == ["a", "b", "resume", "c", "a", "join"]
    assert lane.queued == 0


@pytest.mark.parametrize("mode", ["stop", "cancel", "grant_race"])
async def test_stopped_waiter_cannot_leak_a_decision(mode):
    lane = SessionLane()
    second = item(lane, "b")

    async def blocked():
        async with lane.decision(second) as granted:
            assert not granted

    async with lane.decision(item(lane, "a")):
        task = asyncio.create_task(blocked())
        await asyncio.sleep(0)
        if mode == "stop":
            second.stop.set()
            await asyncio.wait_for(task, 1)
        if mode == "cancel":
            task.cancel()
    if mode == "grant_race":
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    async with asyncio.timeout(1):
        async with lane.decision(item(lane, "last")) as granted:
            assert granted and lane.queued == 0


class TestModel(ChatProvider):
    __test__ = False
    name = "slice-test"

    def __init__(self, *, parallel=1, retry=False):
        self.parallel = parallel
        self.retry = retry
        self.calls = []
        self.busy = 0
        self.peak = 0
        self.got_b = asyncio.Event()
        self.retry_seen = asyncio.Event()
        self.model_gate = asyncio.Event()
        self.model_gate.set()
        self.model_started = asyncio.Event()

    @property
    def tokenizer(self):
        return None

    async def _chat_impl(self, *, messages, tools=None, **kwargs):
        self.busy += 1
        self.peak = max(self.peak, self.busy)
        try:
            who = current_session.get().user_id
            self.calls.append((who, list(messages)))
            if who == "bob":
                self.got_b.set()
                return ProviderResponse("reply to bob")
            if self.retry and not self.retry_seen.is_set():
                self.retry_seen.set()
                raise ProviderRateLimitError()
            if tools and tools[0].name == "request_task_tools":
                return ProviderResponse("", [ToolCall("select", "request_task_tools")])
            if any(m.role == "tool" for m in messages):
                return ProviderResponse("reply to alice")
            self.model_started.set()
            await self.model_gate.wait()
            return ProviderResponse(
                "private draft",
                [ToolCall(f"t{i}", "slow", {"idx": i}) for i in range(self.parallel)],
            )
        finally:
            self.busy -= 1


@asynccontextmanager
async def scenario(
    *,
    parallel=1,
    retry=False,
    enabled=True,
    cap=4,
    reply_first=True,
    safe=True,
    timeout=8,
):
    provider = TestModel(parallel=parallel, retry=retry)
    memory = _MockMemoryStore()
    tools = ToolRegistry()
    started = [asyncio.Event() for _ in range(parallel)]
    gates = [asyncio.Event() for _ in range(parallel)]
    executions = []

    async def slow(*, idx):
        executions.append((current_session.get().user_id, idx))
        started[idx].set()
        await gates[idx].wait()
        return "receipt alice " + str(idx)

    tools.register(
        ToolEntry(
            "slow",
            "fake long job",
            {"type": "object", "properties": {"idx": {"type": "integer"}}},
            slow,
            "test",
            parallel_safe=safe,
        )
    )
    loop = AgentLoop(
        provider=provider,
        context_builder=ContextBuilder(),
        config=AgentLoopConfig(
            retry_backoff_seconds=0.25,
            group_reply_timeout_seconds=3 if reply_first else 0,
        ),
        tool_executor=RegistryToolExecutor(tools),
    )
    router, bus, channels, _ = _make_router(
        agent=loop,
        memory=memory,
        tool_registry=tools,
        config=RouterConfig(group_time_slicing=enabled, group_max_active_runs=cap),
    )
    tracker = router._runner.run_tracker
    channel = channels.get("test")
    await router.start()
    try:
        async with asyncio.timeout(timeout):
            yield (
                provider,
                memory,
                router,
                bus,
                tracker,
                channel,
                started,
                gates,
                executions,
            )
    finally:
        provider.model_gate.set()
        for gate in gates:
            gate.set()
        await router.stop(mode="abort")
        await bus.shutdown(timeout=2)


def msg(name):
    return _message("in-" + name, "request by " + name, user_id=name)


@pytest.mark.parametrize("reply_first", [True, False])
async def test_waiting_tools_let_other_owner_reply_then_refresh_public_context(
    reply_first,
):
    async with scenario(parallel=4, reply_first=reply_first) as (
        model,
        mem,
        router,
        bus,
        tracker,
        channel,
        started,
        gates,
        calls,
    ):
        await _publish(bus, msg("alice"))
        await asyncio.gather(*(e.wait() for e in started))
        a = tracker.get(SESSION_ID)
        assert a.work.phase == Phase.WAITING_TOOLS
        await _publish(bus, msg("bob"))
        await model.got_b.wait()
        b = next(r for r in tracker.all_runs if r is not a)
        await b.task
        assert tracker.all_runs == [a] and not a.task.done()
        assert [(o.text, o.reply_to) for _, o in channel.sent] == [
            ("reply to bob", "in-bob")
        ]
        bob = next(messages for who, messages in model.calls if who == "bob")
        assert not any(m.role == "tool" or "private draft" in m.content for m in bob)
        assert "request by alice" in bob[-1].content
        for gate in reversed(gates[1:]):
            gate.set()
        await asyncio.sleep(0)
        assert not a.task.done()
        gates[0].set()
        await _finish_runs(router)
        assert model.peak == 1
        assert sorted(calls) == [("alice", i) for i in range(4)]
        assert (
            len(
                [
                    ms
                    for who, ms in model.calls
                    if who == "alice" and any(m.role == "tool" for m in ms)
                ]
            )
            == 1
        )
        last = model.calls[-1][1]
        assert [m.metadata["tool_call_id"] for m in last if m.role == "tool"] == [
            "t0",
            "t1",
            "t2",
            "t3",
        ]
        updates = next(m for m in last if m.source == "session_updates")
        assert "reply to bob" in updates.content and "request by bob" in updates.content
        assert "request by alice" not in updates.content
        assert [(o.text, o.reply_to) for _, o in channel.sent][-1] == (
            "reply to alice",
            "in-alice",
        )
        assert [t.content for t in mem.sessions[SESSION_ID] if t.role == "user"] == [
            "request by alice",
            "request by bob",
        ]
        assert not tracker.all_runs


@pytest.mark.parametrize("enabled,cap", [(False, 4), (True, 1)])
async def test_exclusive_compatibility_and_capacity(enabled, cap):
    async with scenario(enabled=enabled, cap=cap) as (
        model,
        _,
        router,
        bus,
        tracker,
        _,
        started,
        gates,
        _,
    ):
        await _publish(bus, msg("alice"))
        await started[0].wait()
        await _publish(bus, msg("bob"))
        assert len(router._pending[SESSION_ID]) == 1
        assert not model.got_b.is_set()
        gates[0].set()
        await _finish_runs(router)
        assert model.got_b.is_set() and not tracker.all_runs


async def test_decision_is_exclusive_but_retry_backoff_releases_it():
    async with scenario(retry=True) as (
        model,
        _,
        router,
        bus,
        tracker,
        _,
        started,
        gates,
        _,
    ):
        await _publish(bus, msg("alice"))
        await model.retry_seen.wait()
        await _publish(bus, msg("bob"))
        await model.got_b.wait()
        assert [u for u, _ in model.calls[:2]] == ["alice", "bob"]
        await started[0].wait()
        gates[0].set()
        await _finish_runs(router)
        assert model.peak == 1 and not tracker.all_runs


async def test_correction_during_generation_discards_stale_tool_decision():
    async with scenario(reply_first=False) as (
        model,
        _,
        router,
        bus,
        tracker,
        _,
        started,
        gates,
        calls,
    ):
        model.model_gate.clear()
        await _publish(bus, msg("alice"))
        await model.model_started.wait()
        assert tracker.get(SESSION_ID).work.amend("use latest version")
        await _publish(bus, msg("bob"))
        await asyncio.sleep(0)
        assert not model.got_b.is_set()
        model.model_gate.set()
        await started[0].wait()
        await model.got_b.wait()
        gates[0].set()
        await _finish_runs(router)
        assert model.peak == 1 and calls == [("alice", 0)]
        assert any("use latest version" in m.content for m in model.calls[-1][1])


async def test_session_switch_invalidates_pending_and_inflight_answers():
    from nahida_bot.core.chat_address import ChatAddress

    async with scenario() as (
        model,
        _,
        router,
        bus,
        tracker,
        channel,
        started,
        gates,
        calls,
    ):
        await _publish(bus, msg("alice"))
        await started[0].wait()
        router.set_active_session(
            ChatAddress("test", "group", "c1"), SESSION_ID + ":new"
        )
        await _finish_runs(router)
        assert not channel.sent and not tracker.all_runs
        assert not any(m.role == "tool" for _, ms in model.calls for m in ms)


async def test_direct_controls_are_owner_scoped_and_target_a_single_revision():
    from nahida_bot.core.chat_address import ChatAddress

    async with scenario() as case:
        model, _, router, bus, tracker, _, started, gates, _ = case
        await _publish(bus, msg("alice"))
        await started[0].wait()
        original = tracker.get(SESSION_ID).work
        await _publish(bus, replace(msg("alice"), message_id="more"))
        assert len(tracker.all_runs) == 2
        other = tracker.all_runs[-1].work

        async def control(actor, action, text="", reply=""):
            message = replace(msg(actor), reply_to=reply)
            context = await router._build_session_context(
                message, ChatAddress("test", "group", "c1"), SESSION_ID, None
            )
            token = current_session.set(context)
            try:
                return router.control_group_work(SESSION_ID, message, action, text)
            finally:
                current_session.reset(token)

        assert original.key not in await control("bob", "list")
        assert "No matching" in await control("bob", "stop", original.key)
        assert "No matching" in await control(
            "bob", "steer", "#" + original.key + " malicious"
        )
        assert "Multiple" in await control("alice", "stop")
        assert original.key in await control("alice", "list")
        assert "Correction queued" in await control(
            "alice", "steer", "keep the blue one", "in-alice"
        )
        assert original.changes == ["keep the blue one"] and other.revision == 0
        assert "Stop requested" in await control("alice", "stop", "#" + other.key)
        assert not original.stop.is_set() and other.stop.is_set()
        gates[0].set()
        await _finish_runs(router)
        assert not tracker.all_runs and model.peak == 1


async def test_active_limit_leaves_a_slot_for_a_different_sender():
    async with scenario() as case:
        model, _, router, bus, tracker, _, started, gates, _ = case
        for i in range(5):
            await _publish(bus, replace(msg("alice"), message_id=f"a{i}"))
        await started[0].wait()
        assert len(tracker.all_runs) == 3
        assert len(router._pending[SESSION_ID]) == 2
        await _publish(bus, msg("bob"))
        await model.got_b.wait()
        gates[0].set()
        await _finish_runs(router)
        assert not tracker.all_runs and not router._pending


async def test_abort_unwinds_multiple_waiting_tool_jobs():
    async with scenario() as case:
        _, _, router, bus, tracker, _, started, _, calls = case
        for person in ["alice", "charlie"]:
            await _publish(bus, msg(person))
        while len(calls) < 2:
            await asyncio.sleep(0.001)
        runs = tracker.all_runs
        await router.stop(mode="abort", abort_timeout_seconds=1)
        assert len(runs) == 2 and not tracker.all_runs
        assert all(run.stop_event.is_set() and run.task.done() for run in runs)
        assert all(run.work.phase == Phase.FINISHED for run in runs)


async def test_stale_sequential_side_effect_is_skipped_after_amendment():
    async with scenario(parallel=2, safe=False) as case:
        model, _, router, bus, tracker, _, started, gates, calls = case
        await _publish(bus, msg("alice"))
        await started[0].wait()
        active = tracker.get(SESSION_ID)
        active.work.amend("new constraints")
        gates[0].set()
        await _finish_runs(router)
        assert calls == [("alice", 0)] and not started[1].is_set()
        assert "request_updated" in model.calls[-1][1][-1].content
        assert (
            "new constraints"
            in next(m for m in model.calls[-1][1] if m.source == "user_input").content
        )


async def test_slow_tool_limit_is_one_lifetime_across_slices():
    from tests.test_agent_loop import _QueuedProvider, _RecorderToolExecutor
    from nahida_bot.agent.providers import ToolDefinition
    from nahida_bot.agent.metrics import MetricsCollector
    from nahida_bot.agent.runtime.transcript import GroupReplayWindow
    from datetime import UTC, datetime

    work = item(SessionLane(), "alice")
    provider = _QueuedProvider(
        responses=[
            ProviderResponse("", tool_calls=[ToolCall(str(i), "x")]) for i in range(11)
        ]
    )
    executor = _RecorderToolExecutor()
    loop = AgentLoop(
        provider=provider,
        context_builder=ContextBuilder(),
        metrics=MetricsCollector(),
        config=AgentLoopConfig(max_steps=10),
        tool_executor=executor,
    )
    events = [
        e
        async for e in loop.run_stream(
            user_message="request",
            system_prompt="sys",
            work=work,
            stop_event=work.stop,
            tools=[ToolDefinition("x", "x", {"type": "object"})],
            origin="user_input",
        )
    ]
    done = events[-1]
    assert done.steps == 10 and done.terminal_reason == "max_steps_reached"
    assert len(executor.calls) == 10 and provider.calls == 10
    assert len([e for e in events if e.type == "done"]) == 1
    first = done.ordered_transcript[0]
    now = datetime.now(UTC)
    window = GroupReplayWindow(now, None, frozenset(), owner="alice")
    assert window.includes({}, first, now)
    assert not replace(window, owner="bob").includes({}, first, now)


async def test_paging_and_run_budget_survive_many_yields():
    from tests.test_agent_loop import _QueuedProvider
    from nahida_bot.plugins.builtin.tools.workspace import WorkspaceTools
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import json

    class Script(_QueuedProvider):
        async def _chat_impl(self, *, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return ProviderResponse(
                    "", [ToolCall("read", "workspace_read", {"path": "x"})]
                )
            ref = json.loads(
                next(
                    m.content
                    for m in messages
                    if m.source == "tool_result:workspace_read"
                )
            )["preview"]["ref"]
            if self.calls <= 11:
                return ProviderResponse(
                    "",
                    [
                        ToolCall(
                            str(self.calls),
                            "read_tool_output",
                            {"ref": ref, "offset": 15000, "limit": 8},
                        )
                    ],
                )
            assert "MIDPOINT" in messages[-1].content
            return ProviderResponse("ok")

    provider = Script()
    registry = ToolRegistry()
    api = SimpleNamespace(
        workspace_read=AsyncMock(
            return_value="资料" * 7500 + "MIDPOINT" + "资料" * 7500
        )
    )
    for d in WorkspaceTools(api).definitions():
        registry.register(
            ToolEntry(
                d.name, d.description, d.parameters, d.handler, "builtin-commands"
            )
        )
    executor = RegistryToolExecutor(registry)
    loop = AgentLoop(
        provider=provider,
        context_builder=ContextBuilder(),
        config=AgentLoopConfig(
            max_steps=15, tool_output_token_overrides={"workspace_read": 500}
        ),
        tool_executor=executor,
    )
    work = item(SessionLane(), "alice")
    events = [
        e
        async for e in loop.run_stream(
            user_message="read",
            system_prompt="",
            work=work,
            stop_event=work.stop,
            tools=executor.definitions(),
        )
    ]
    assert events[-1].final_response == "ok" and work.decisions == 12
    api.workspace_read.assert_awaited_once()


async def test_long_mention_stays_quiet_and_original_message_still_controls_work(
    monkeypatch,
):
    from nahida_bot.core.chat_address import ChatAddress

    async with scenario(timeout=20) as case:
        _, memory, router, bus, tracker, channel, started, gates, _ = case
        await _publish(bus, replace(msg("alice"), mentions_bot=True))
        await started[0].wait()
        work = tracker.get(SESSION_ID).work
        # Move past the old eight-second timer while the tool is still blocked.
        loop = asyncio.get_running_loop()
        clock = loop.time
        monkeypatch.setattr(loop, "time", lambda: clock() + 9)
        await asyncio.sleep(0.01)
        assert not channel.sent
        assert not any(t.role == "assistant" for t in memory.sessions[SESSION_ID])
        assert work.message_ids == ("in-alice",)
        command = replace(msg("alice"), reply_to="in-alice")
        context = await router._build_session_context(
            command, ChatAddress("test", "group", "c1"), SESSION_ID, None
        )
        token = current_session.set(context)
        try:
            assert "Correction queued" in await router.steer_message(
                "use a new size", command, SESSION_ID
            )
        finally:
            current_session.reset(token)
        gates[0].set()
        await _finish_runs(router)
        assert [m.text for _, m in channel.sent] == ["reply to alice"]
        assert [
            t.content for t in memory.sessions[SESSION_ID] if t.role == "assistant"
        ] == ["reply to alice"]


async def test_brief_mention_only_sends_the_answer():
    async with scenario() as case:
        _, _, router, bus, _, channel, started, gates, _ = case
        await _publish(bus, replace(msg("alice"), mentions_bot=True))
        await started[0].wait()
        gates[0].set()
        await _finish_runs(router)
        assert [m.text for _, m in channel.sent] == ["reply to alice"]


async def test_inflight_resource_barrier_does_not_block_chat_and_rechecks_stop():
    async with scenario(safe=False) as case:
        model, _, router, bus, tracker, _, started, gates, calls = case
        await _publish(bus, msg("alice"))
        await started[0].wait()
        await _publish(bus, msg("charlie"))
        other = tracker.all_runs[-1]
        while other.work.phase != Phase.WAITING_TOOLS:
            await asyncio.sleep(0.005)
        await _publish(bus, msg("bob"))
        await model.got_b.wait()
        other.stop_event.set()
        await asyncio.wait_for(other.task, 1)
        assert calls == [("alice", 0)]
        gates[0].set()
        await _finish_runs(router)
        assert calls == [("alice", 0)]


async def test_aged_out_group_input_is_not_silently_dropped():
    async with scenario(cap=1) as case:
        model, _, router, bus, _, channel, started, gates, _ = case
        await _publish(bus, msg("alice"))
        await started[0].wait()
        await _publish(bus, msg("bob"))
        q = router._pending[SESSION_ID]
        q[0] = replace(q[0], queued_at=q[0].queued_at - 1000)
        gates[0].set()
        await _finish_runs(router)
        assert not model.got_b.is_set()
        assert any(m.reply_to == "in-bob" and "过期" in m.text for _, m in channel.sent)


async def test_hundred_fast_batches_give_direct_message_a_turn():
    from nahida_bot.agent.providers import ToolDefinition
    from tests.test_agent_loop import _RecorderToolExecutor

    loop_lane = SessionLane()
    a, b = item(loop_lane, "alice"), item(loop_lane, "bob")
    order = []
    entered = asyncio.Event()

    class Fast(ChatProvider):
        name = "quick"

        @property
        def tokenizer(self):
            return None

        async def _chat_impl(self, *, messages, **kwargs):
            who = next(m for m in messages if m.role == "user").content
            order.append(who)
            if who == "alice" and order.count(who) <= 100:
                if order.count(who) == 3:
                    entered.set()
                    await asyncio.sleep(0)
                return ProviderResponse("", [ToolCall(str(len(order)), "lookup")])
            return ProviderResponse("done")

    executor = _RecorderToolExecutor()
    agent = AgentLoop(
        provider=Fast(),
        context_builder=ContextBuilder(),
        config=AgentLoopConfig(max_steps=102),
        tool_executor=executor,
    )

    async def run(w):
        events = [
            e
            async for e in agent.run_stream(
                user_message=w.owner,
                system_prompt="sys",
                work=w,
                stop_event=w.stop,
                tools=[ToolDefinition("lookup", "lookup", {"type": "object"})],
            )
        ]
        return events[-1]

    long = asyncio.create_task(run(a))
    await asyncio.wait_for(entered.wait(), 3)
    quick = await asyncio.wait_for(run(b), 3)
    done = await asyncio.wait_for(long, 8)
    assert quick.steps == 1 and done.steps == 101
    assert order.index("bob") == 3 and len(executor.calls) == 100
    assert not loop_lane.queued
