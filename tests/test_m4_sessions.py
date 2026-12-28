"""Run real Rust grants through SessionRunner, Router, Cron and the agent driver."""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nahida_bot.agent.orchestration import (
    AgentOrchestrator,
    LocalAgentRunExecutor,
    SQLiteBackgroundTaskStore,
    SubagentSpec,
)
from nahida_bot.agent.loop import LoopEvent
from nahida_bot.agent.providers import ProviderResponse
from nahida_bot.agent.tokenization import CharacterEstimateTokenizer
from nahida_bot.core.context import SessionContext, current_agent_run, current_session
from nahida_bot.core.session_runner import ActiveRunTracker, SessionRunner
from nahida_bot.core.task_runtime.native_lane import NativeSessionLane, require_native
from nahida_bot.core.task_runtime.slices import SessionLane
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.coordination import (
    CoordinationConflict,
    CoordinationStore,
)
from nahida_bot.scheduler.service import SchedulerService
from tests.test_message_router import _MockAgentLoop
from tests.test_pending_message_batch import (
    SESSION_ID,
    _finish_runs,
    _message,
    _publish,
)
from tests.test_scheduler import _job
from tests.test_session_slices import msg, scenario


@pytest.fixture
async def store(tmp_path, monkeypatch):
    try:
        require_native()
    except RuntimeError:
        if os.environ.get("NAHIDA_REQUIRE_M4") == "1":
            raise
        pytest.skip("M4 wheel not built")

    def no_python_grant(*_):
        pytest.fail("a second scheduler was called")

    monkeypatch.setattr(SessionLane, "_dispatch", no_python_grant)
    engine = DatabaseEngine(tmp_path / "m4.db")
    await engine.initialize()
    try:
        async with asyncio.timeout(12):
            yield CoordinationStore(engine)
    finally:
        await engine.close()


def test_explicit_native_choice_refuses_stale_wheel(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "nahida_exec_native", SimpleNamespace(API_VERSION=1)
    )
    with pytest.raises(RuntimeError, match="Incompatible M4"):
        ActiveRunTracker(native_store=MagicMock())
    with pytest.raises(ValueError, match="durable"):
        SessionRunner(coordination_backend="rust")


async def test_s1_whole_turn_holds_through_commit_and_waiter_cancellation(
    store, monkeypatch
):
    runner = SessionRunner(
        agent_loop=_MockAgentLoop(),
        coordination_backend="rust",
        coordination_store=store,
    )
    entered, release = asyncio.Event(), asyncio.Event()
    original = runner._persist_session_run

    async def persist(runtime, done):
        if runtime.request.user_message == "A":
            entered.set()
            await release.wait()
        await original(runtime, done)

    monkeypatch.setattr(runner, "_persist_session_run", persist)

    async def run(name, session="same"):
        await runner.run(user_message=name, session_id=session, system_prompt="")

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(run("A"))
        await entered.wait()
        stopped = group.create_task(run("B"))
        group.create_task(run("C"))
        await run("D", "other")
        stopped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopped
        assert len(runner.agent.calls) == 2
        release.set()
    assert len(runner.agent.calls) == 3


@pytest.mark.parametrize("retry", [False, True])
async def test_s2_rust_group_and_main_cron_share_one_lease(store, retry):
    async with scenario(parallel=4, reply_first=False, retry=retry) as (
        model,
        _,
        router,
        bus,
        _,
        channel,
        started,
        gates,
        calls,
    ):
        runner = router._runner
        runner._run_tracker = tracker = ActiveRunTracker(native_store=store)
        runner.coordination_store = store
        runner.orchestrator = AgentOrchestrator(
            executor=LocalAgentRunExecutor(runner),
            task_store=SQLiteBackgroundTaskStore(store._engine),
            task_graph=require_native().TaskGraph(),
        )
        runner.agent.context_builder.tokenizer = CharacterEstimateTokenizer()
        runner.agent.tool_executor._permit_pool = require_native().PermitPool(64)
        runner.agent.tool_executor._store = store
        router._channels.coordination_store = store
        model.model_gate.clear()
        await _publish(bus, msg("alice"))
        await model.model_started.wait()
        lane = tracker.get(SESSION_ID).work.lane
        assert isinstance(lane, NativeSessionLane)
        scheduler = SchedulerService(
            MagicMock(),
            runner=runner,
            channel_registry=router._channels,
            coordination_store=store,
        )
        job = replace(
            _job(),
            chat_type="group",
            platform="test",
            created_by_user_id="bob",
            session_key=SESSION_ID,
            created_from_session_id=SESSION_ID,
        )
        async with asyncio.TaskGroup() as group:
            cron = group.create_task(scheduler._execute_fire(job))
            while not lane.queued:
                assert not cron.done()
                await asyncio.sleep(0)
            assert not model.got_b.is_set()
            model.model_gate.set()
            await asyncio.gather(*(event.wait() for event in started))
            await cron
            assert model.got_b.is_set() and model.peak == 1
            assert [m.text for _, m in channel.sent] == ["reply to bob"]
            for gate in reversed(gates):
                gate.set()
            await _finish_runs(router)
        assert sorted(calls) == [("alice", i) for i in range(4)]
        assert [m.text for _, m in channel.sent] == ["reply to bob", "reply to alice"]
        await scheduler._execute_fire(job)
        assert len(channel.sent) == 2 and lane.queued == 0 and not lane._drivers
        receipts = await store._engine.fetch_all(
            "SELECT state,receipt FROM coordination_effects WHERE kind='tool_call'"
        )
        assert [tuple(row) for row in receipts] == [
            ("confirmed", "handler_returned")
        ] * 4
        assert runner.agent.tool_executor._permit_pool.snapshot == (64, 0, 0)


async def test_revision_fenced_while_waiting_for_commit_and_on_resume(
    store, monkeypatch
):
    tracker = ActiveRunTracker(native_store=store)
    item = tracker.new_work("chat", asyncio.Event(), "alice", ("message",))
    lane = item.lane
    original = store.commit_decision

    async def edit(**kwargs):
        assert item.amend("correction")
        monkeypatch.setattr(store, "commit_decision", original)
        return await original(**kwargs)

    monkeypatch.setattr(store, "commit_decision", edit)
    async with lane.drive(item, whole=False):
        assert await item.acquire()
        assert not await lane.record_decision(item, 0, ProviderResponse("stale"))
        await item.release()
        assert await item.acquire()
        assert await lane.record_decision(item, 1, ProviderResponse("corrected"))
        await item.release()
    assert lane.queued == 0 and not lane._drivers


async def test_lost_ack_replays_write_not_agent_and_conflict_blocks_only_one_lane(
    store, monkeypatch
):
    runner = SessionRunner(
        agent_loop=_MockAgentLoop(),
        coordination_store=store,
        coordination_backend="rust",
    )
    original = store.commit_decision
    keys = []

    async def lost(**kwargs):
        keys.append(kwargs["commit_id"])
        version = await original(**kwargs)
        if len(keys) == 1:
            raise OSError("commit acknowledgement lost")
        return version

    monkeypatch.setattr(store, "commit_decision", lost)
    await runner.run(user_message="ok", session_id="a", system_prompt="")
    assert keys[0] == keys[1] and len(runner.agent.calls) == 1

    async def reject(**kwargs):
        raise CoordinationConflict("fenced")

    monkeypatch.setattr(store, "commit_decision", reject)
    with pytest.raises((CoordinationConflict, RuntimeError)):
        await runner.run(user_message="blocked", session_id="b", system_prompt="")
    monkeypatch.setattr(store, "commit_decision", original)
    with pytest.raises(RuntimeError, match="reconciliation"):
        await runner.run(user_message="blocked", session_id="b", system_prompt="")
    await runner.run(user_message="again", session_id="a", system_prompt="")
    assert len(runner.agent.calls) == 2


async def test_real_root_cancels_only_attached_child(store):
    graph = require_native().TaskGraph()
    children = []
    released = asyncio.Event()

    class Agent(_MockAgentLoop):
        async def run_stream(self, **kwargs):
            ctx = current_agent_run.get()
            assert ctx and ctx.task_id
            if ctx.depth:
                await released.wait()
            else:
                for flag in (True, False):
                    child = await service.spawn_subagent(
                        SubagentSpec(task="local", notify_policy="silent"),
                        attached=flag,
                    )
                    assert child.parent_task_id == ctx.task_id
                    children.append(child.task_id)
            yield LoopEvent(
                type="done", final_response="ok", terminal_state="completed"
            )

    runner = SessionRunner(
        agent_loop=Agent(), coordination_backend="rust", coordination_store=store
    )
    service = AgentOrchestrator(
        executor=LocalAgentRunExecutor(runner),
        task_store=SQLiteBackgroundTaskStore(store._engine),
        task_graph=graph,
    )
    runner.orchestrator = service
    token = current_session.set(
        SessionContext(platform="test", chat_id="group", session_id="root")
    )
    try:
        async with asyncio.timeout(5):
            await runner.run(user_message="root", session_id="root", system_prompt="")
            assert current_agent_run.get() is None
            assert graph.get(children[0])["status"] == "cancelled"
            assert graph.get(children[1])["status"] in ("queued", "running")
            released.set()
            result = await service.wait_for_task(children[1], timeout_seconds=3)
            assert result.status.value == "succeeded"
    finally:
        released.set()
        current_session.reset(token)
        await service.shutdown(timeout=1)


async def test_foreign_lease_and_grant_cancellation_do_not_leak(store):
    tracker = ActiveRunTracker(native_store=store)
    first = tracker.new_work("turn", asyncio.Event(), "a", ("in-a",))
    next_item = tracker.new_work("turn", asyncio.Event(), "b", ("in-b",))
    lane = first.lane

    async def wait_for_grant():
        async with lane.drive(next_item, whole=True):
            pytest.fail("cancelled waiter entered")

    async with lane.drive(first, whole=True) as granted:
        assert granted
        waiting = asyncio.create_task(wait_for_grant())
        while not lane.queued:
            await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    assert not lane.queued and not lane._drivers
    third = tracker.new_work("turn", asyncio.Event(), "c", ("in-c",))
    async with lane.drive(third, whole=True) as granted:
        assert granted
        other = require_native().SessionLane(981, 1, 8)
        other_task = other.submit(1, [1], False, 2**64 - 1)
        with pytest.raises(RuntimeError, match="Stale"):
            lane._core.stop(other_task)
        assert lane._core.current(lane._drivers[third].grant)


async def test_control_and_delivery_have_independent_rust_slots(store):
    from nahida_bot.plugins.commands import CommandEntry
    from tests.test_message_router import _make_router

    router, bus, channels, commands = _make_router()
    channels.coordination_store = store
    channels.delivery_permits = require_native().PermitPool(1)
    commands.permits = require_native().PermitPool(1)
    observed = []

    async def action(**kwargs):
        observed.append(commands.permits.snapshot)
        return "pong"

    commands.register(CommandEntry("ping", action, "test", (), "local"))
    await router.start()
    try:
        inbound = _message("control-1", "/ping")
        await _publish(bus, inbound)
        await _publish(bus, inbound)
        assert observed == [(0, 1, 0)]
        assert [
            tuple(row)
            for row in await store._engine.fetch_all(
                "SELECT state, receipt FROM coordination_effects WHERE kind='command'"
            )
        ] == [("confirmed", "handler_returned")]
        assert len(channels.get("test").sent) == 1
        assert (
            commands.permits.snapshot == channels.delivery_permits.snapshot == (1, 0, 0)
        )
    finally:
        await router.stop()
        await bus.shutdown(timeout=1)


async def test_cron_script_requires_real_authority_before_dispatch(store):
    from unittest.mock import AsyncMock
    from nahida_bot.core.exec_state import ExecResult
    from tests.test_m4_occurrence import _script_job, _ScriptRunner

    runner = _ScriptRunner(ExecResult(0, started=True, cleanup_succeeded=True))
    pool = require_native().PermitPool(1)
    policy = SimpleNamespace(authorize_call=AsyncMock())
    scheduler = SchedulerService(
        MagicMock(),
        exec_runner=runner,
        coordination_store=store,
        script_permits=pool,
        authorization=policy,
    )
    job = _script_job()
    with pytest.raises(Exception, match="missing_script_authority"):
        await scheduler._execute_fire(job)
    assert runner.calls == 0
    await scheduler._execute_fire(replace(job, sender_account_key="test:user:owner"))
    assert runner.calls == 1 and pool.snapshot == (1, 0, 0)
    policy.authorize_call.assert_awaited_once()


@pytest.mark.parametrize(
    "terminal,expected",
    [("failed", "failed"), ("cancelled", "cancelled"), ("incomplete", "failed")],
)
async def test_normal_iteration_end_does_not_fabricate_success(
    store, terminal, expected
):
    graph = require_native().TaskGraph()

    class Agent(_MockAgentLoop):
        async def run_stream(self, **kwargs):
            self.task_id = current_agent_run.get().task_id
            yield LoopEvent(type="done", terminal_state=terminal)

    agent = Agent()
    runner = SessionRunner(
        agent_loop=agent, coordination_store=store, coordination_backend="rust"
    )
    service = AgentOrchestrator(
        executor=LocalAgentRunExecutor(runner),
        task_store=SQLiteBackgroundTaskStore(store._engine),
        task_graph=graph,
    )
    runner.orchestrator = service
    await runner.run(user_message="test", session_id="session", system_prompt="")
    assert graph.get(agent.task_id)["status"] == expected


async def test_delivery_failure_closes_stream_before_next_driver(store, monkeypatch):
    from tests.test_message_router import _make_router

    closed = asyncio.Event()
    observed = []

    class Agent(_MockAgentLoop):
        async def run_stream(self, **kwargs):
            try:
                yield LoopEvent(type="text", text="offline")
                yield LoopEvent(type="done", terminal_state="completed")
            finally:
                closed.set()

    router, bus, channels, _ = _make_router(agent=Agent())
    runner = router._runner
    runner._run_tracker = ActiveRunTracker(native_store=store)
    runner.coordination_store = channels.coordination_store = store
    finish = router._finish_agent_run

    async def observe_finish(request, outcome):
        observed.append(
            (
                closed.is_set(),
                outcome.crashed,
                len(request.work.lane._drivers) if request.work else 0,
            )
        )
        await finish(request, outcome)

    async def lost(*args, **kwargs):
        raise OSError("lost ack")

    monkeypatch.setattr(router, "_handle_agent_event", lost)
    monkeypatch.setattr(router, "_finish_agent_run", observe_finish)
    await router.start()
    try:
        await _publish(bus, _message("lost-1", "hello"))
        await _finish_runs(router)
        assert observed == [(True, True, 0)]
        assert runner.run_tracker.coordination_status["blocked_sessions"] == 0
    finally:
        await router.stop()
        await bus.shutdown(timeout=1)


@pytest.mark.parametrize("stop", [True, False])
async def test_plugin_generation_fences_task_admission_and_releases_slot(
    store, tmp_path, monkeypatch, stop
):
    from nahida_bot.core.channel_registry import ChannelRegistry
    from nahida_bot.core.tasks import TaskManager
    from tests.test_api_bridge import _api

    api, *_ = _api(tmp_path)
    api._channel_registry = ChannelRegistry()
    api._channel_registry.coordination_store = store
    tasks = api._task_manager = TaskManager()
    tasks.coordination_store = store
    pool = tasks.permits = require_native().PermitPool(1)
    begin = store.begin_effect
    api.activate_registrations()
    calls = []

    async def admit(**kwargs):
        record = await begin(**kwargs)
        if stop:
            api.deactivate_registrations()
            api.activate_registrations()
        return record

    async def task():
        calls.append((pool.snapshot, current_agent_run.get()))

    monkeypatch.setattr(store, "begin_effect", admit)
    try:
        api.spawn_task("owned", task())
        running = tasks._tasks["bridge-test:owned"].task
        if stop:
            with pytest.raises(PermissionError):
                await running
            assert calls == []
        else:
            await running
            assert calls == [((0, 1, 0), None)]
        assert pool.snapshot == (1, 0, 0)
        row = await store._engine.fetch_one(
            "SELECT state FROM coordination_effects WHERE kind='plugin_task'"
        )
        assert row[0] == ("unstarted" if stop else "confirmed")
    finally:
        await tasks.shutdown(timeout=1)
        api.deactivate_registrations()
        await api._event_bus.shutdown(timeout=1)
