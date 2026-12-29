"""Admission, retirement and recovery across the real M4 adapters."""

import asyncio
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nahida_bot.agent.tokenization import CharacterEstimateTokenizer
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.session_runner import ActiveRunTracker, SessionRunner
from nahida_bot.core.task_runtime.native_lane import require_native
from nahida_bot.identity.resolver import IdentityResolver
from nahida_bot.scheduler.models import SchedulerConfig
from nahida_bot.scheduler.service import SchedulerService
from tests import test_m4_occurrence, test_m4_permits
from tests.test_m4_occurrence import (
    _SCRIPT_KIND,
    _Agent,
    _agent_job,
    _claim,
    _effect_binding,
    _script_job,
    _seed_effect,
    _service,
)
from tests.test_message_router import _make_router, _MockAgentLoop
from tests.test_pending_message_batch import SESSION_ID, _finish_runs, _publish
from tests.test_session_slices import msg, scenario
from tests.test_scheduler import _Channel, _Channels

env = test_m4_occurrence.env
session = test_m4_permits.session


@pytest.fixture(autouse=True)
def _require_m4():
    try:
        require_native()
    except RuntimeError:
        if os.getenv("NAHIDA_REQUIRE_M4") == "1":
            raise
        pytest.skip("M4 native module not installed")


def native(router, store):
    runner = router._runner
    runner._run_tracker = ActiveRunTracker(native_store=store)
    runner.coordination_store = router._channels.coordination_store = store
    router._channels.delivery_permits = require_native().PermitPool(64)
    if hasattr(runner.agent, "context_builder"):
        runner.agent.context_builder.tokenizer = CharacterEstimateTokenizer()
    return runner


@pytest.mark.parametrize("pause_at", ["route_input", "channel_send", "steady"])
async def test_session_switch_during_effect_write(env, monkeypatch, pause_at):
    db, _, store = env
    async with scenario(reply_first=False) as (model, _, router, bus, _, channel, *_):
        runner = native(router, store)
        original = store.begin_effect
        before, resume = asyncio.Event(), asyncio.Event()

        async def delayed(**kw):
            record = await original(**kw)
            if kw["kind"] == ("channel_send" if pause_at == "steady" else pause_at):
                before.set()
                await resume.wait()
            return record

        monkeypatch.setattr(store, "begin_effect", delayed)
        pending = asyncio.create_task(_publish(bus, msg("bob")))
        await asyncio.wait_for(before.wait(), 3)
        address = ChatAddress.parse(SESSION_ID)
        old = runner.run_tracker.get(SESSION_ID)
        if pause_at != "steady":
            router.set_active_session(address, SESSION_ID + ":fresh")
        invalidated = bool(old and old.work and old.work.invalidated)
        resume.set()
        await pending
        await _finish_runs(router)
        sent = [m.text for _, m in channel.sent]
        if pause_at == "steady":
            assert sent == ["reply to bob"]
            return
        if pause_at == "channel_send":
            assert invalidated
        assert not sent
        if pause_at == "route_input":
            assert not model.calls


async def test_stable_id_with_optional_identity_changed(env):
    db, _, store = env
    agent = _MockAgentLoop()
    router, bus, channels, _ = _make_router(agent=agent)
    native(router, store)
    await router.start()
    try:
        identity_store = SimpleNamespace(
            record_observation=AsyncMock(),
            resolve_account=AsyncMock(return_value=(None, "none")),
        )
        for enabled in (False, True):
            router._identity_resolver = IdentityResolver(
                identity_store, enabled=enabled
            )
            await _publish(bus, msg("bob"))
            await _finish_runs(router)
        rows = await db.fetch_one(
            "SELECT count(*),count(distinct scope),count(distinct operation_id) FROM coordination_effects WHERE kind='route_input'"
        )
        assert rows is not None and tuple(rows) == (1, 1, 1)
        assert len(channels.get("test").sent) == len(agent.calls) == 1
    finally:
        await router.stop()
        await bus.shutdown(timeout=2)


@pytest.mark.parametrize("state", ["confirmed", "unknown"])
async def test_sender_scoped_legacy_receipt_survives_identity_toggle(env, state):
    from nahida_bot.core.task_runtime.effects import digest

    _, _, store = env
    agent = _MockAgentLoop()
    router, bus, _, _ = _make_router(agent=agent)
    native(router, store)
    message = msg("bob")
    ctx = await router._build_session_context(
        message, ChatAddress.parse(SESSION_ID), SESSION_ID, None
    )
    key = dict(
        scope=digest("inbound", SESSION_ID, ctx.actor_account_key, "user_input"),
        operation_id=digest(message.message_id),
        fingerprint=digest(
            ctx.actor_account_key, message.user_id, message.text, message.reply_to
        ),
    )
    attempt = await store.begin_effect(kind="route_input", **key)
    if state == "confirmed":
        await store.confirm_effect(
            **key, attempt_id=attempt.attempt_id, receipt="routed"
        )
    else:
        await store.unknown_effect(**key, attempt_id=attempt.attempt_id)
    await router.start()
    try:
        await _publish(bus, message)
        await _finish_runs(router)
        assert not agent.calls
    finally:
        await router.stop()
        await bus.shutdown(timeout=2)


async def test_capacity_not_unknown_cron(env):
    db, repo, store = env
    job = _agent_job(
        mode="interval", fire_at=None, interval_seconds=3600, session_mode="main"
    )
    await repo.insert_job(job)
    (claimed,) = await _claim(repo)
    agent = _Agent()
    runner = SessionRunner(
        agent_loop=agent,
        coordination_backend="rust",
        coordination_store=store,
        max_session_tasks=1,
    )
    channel = _Channel()
    scheduler = SchedulerService(
        repo,
        runner=runner,
        coordination_store=store,
        channel_registry=_Channels(channel),
    )
    work = runner.run_tracker.new_work(
        job.session_key, asyncio.Event(), "one", ("occupied",)
    )
    async with work.lane.drive(work, whole=True):
        await scheduler._fire_job(claimed)
    saved = await repo.get_job(job.job_id)
    states = [
        r[0]
        for r in await db.fetch_all(
            "SELECT state FROM coordination_effects WHERE kind='cron_agent'"
        )
    ]
    assert agent.calls == 0 and states == ["unstarted"]
    assert (
        saved.is_active
        and saved.next_fire_at == claimed.next_fire_at
        and not saved.failure_count
        and saved.claimed_at is None
    )
    (retry,) = await _claim(repo)
    await scheduler._fire_job(retry)
    assert agent.calls == 1 and len(channel.sent) == 1
    assert (await repo.get_job(job.job_id)).run_count == 1


async def test_recover_proven_unstarted_script(env):
    db, repo, store = env
    job = _script_job()
    await repo.insert_job(job)
    (claimed,) = await _claim(repo)
    record = await _seed_effect(store, claimed)
    scope, operation_id, fingerprint = _effect_binding(claimed, _SCRIPT_KIND)
    assert await store.abort_unstarted(
        scope=scope,
        operation_id=operation_id,
        fingerprint=fingerprint,
        attempt_id=record.attempt_id,
    )
    # Crash after abort_unstarted committed, before release_claim.
    await db.close()
    await db.initialize()
    await store.recover_pending()
    svc = _service(
        repo, store=store, config=SchedulerConfig(memory_dreaming_enabled=False)
    )
    await svc.start()
    await svc.stop()
    saved = await repo.get_job(job.job_id)
    row = await db.fetch_one(
        "SELECT state FROM coordination_effects WHERE kind='cron_script'"
    )
    assert row and row[0] == "unstarted"
    assert (
        saved.is_active
        and not saved.claimed_at
        and saved.next_fire_at == claimed.next_fire_at
    )


async def test_router_after_lost_confirmation(env, monkeypatch):
    db, _, store = env
    async with scenario(reply_first=False) as (model, _, router, bus, _, channel, *_):
        native(router, store)
        received = []

        async def send(target, message):
            received.append(message.text)
            if len(received) == 1:
                raise TimeoutError("receipt lost after acceptance")
            return "ack-2"

        monkeypatch.setattr(channel, "send_message", send)
        await _publish(bus, replace(msg("bob"), mentions_bot=True))
        await _finish_runs(router)
        assert received == ["reply to bob"]


@pytest.mark.parametrize(
    "settings",
    [(False, False), (True, True), (False, True)],
    ids=["off-off", "on-on", "off-on"],
)
async def test_command_same_platform_id_after_restart(env, settings):
    from nahida_bot.plugins.commands import CommandEntry

    db, _, store = env
    observed = []

    async def action(**kw):
        observed.append(kw["inbound"].message_id)
        return "ok"

    for enabled in settings:
        router, bus, channels, commands = _make_router()
        channels.coordination_store = store
        commands.permits = require_native().PermitPool(1)
        commands.register(CommandEntry("ping", action, "test", (), "local"))
        identity_store = SimpleNamespace(
            record_observation=AsyncMock(),
            resolve_account=AsyncMock(return_value=(None, "none")),
        )
        router._identity_resolver = IdentityResolver(identity_store, enabled=enabled)
        await router.start()
        try:
            for _ in range(2):
                await _publish(bus, replace(msg("bob"), text="/ping"))
        finally:
            await router.stop()
            await bus.shutdown(timeout=1)
        await db.close()
        await db.initialize()
        await store.recover_pending()
    assert observed == ["in-bob"]


async def test_known_nonstart_not_ambiguous(env, session):
    from nahida_bot.core.context import AgentRunContext, current_agent_run
    from nahida_bot.core.exec_state import ExecOutcome, ExecResult
    from nahida_bot.plugins.builtin.commands import BuiltinCommandsPlugin
    from tests.test_m4_permits import (
        ACTOR,
        AuthorizationGate,
        ToolCall,
        _batch,
        _executor,
    )

    db, _, store = env
    result = ExecResult(
        started=False, cleanup_succeeded=True, termination_reason="queue_full"
    )
    assert result.outcome == ExecOutcome.DEFERRED
    runner = SimpleNamespace(
        run=AsyncMock(return_value=result), resolve_tool_timeout=lambda _: 5
    )
    plugin = SimpleNamespace(
        _exec_runner=runner,
        _resolve_exec_cwd=lambda _: (None, []),
        _format_working_directory=lambda *_: "tmp",
    )
    _, entry, executor = _executor(
        require_native().PermitPool(1), "exec", requires_admin=True
    )
    executor._store = store

    async def execute(**kw):
        return await BuiltinCommandsPlugin._tool_exec(plugin, **kw)

    entry.handler.side_effect = execute
    token = current_agent_run.set(AgentRunContext("run", "sid", "sid", task_id="task"))
    try:
        response = await _batch(
            executor,
            AuthorizationGate(frozenset([ACTOR])),
            ToolCall("id", "exec", {"command": "never executed"}),
        )
        assert response["error"]["code"] == "queue_full"
        runner.run.assert_awaited_once()
        row = await db.fetch_one(
            "SELECT state,receipt FROM coordination_effects WHERE kind='tool_call'"
        )
        assert row and tuple(row) == ("confirmed", "handler_failed")
    finally:
        current_agent_run.reset(token)


async def test_child_start_write_failure_must_leave_terminal(env):
    from nahida_bot.agent.orchestration import (
        AgentOrchestrator,
        SQLiteBackgroundTaskStore,
        SubagentSpec,
    )
    from nahida_bot.core.context import current_session
    from tests.test_m4_graph import _session

    db, _, _ = env
    async with db.write_transaction():
        await db.execute("""
          CREATE TRIGGER reject_running BEFORE UPDATE OF status ON background_tasks
          WHEN NEW.status='running'
          BEGIN SELECT RAISE(ABORT,'simulated write failure'); END""")
    graph = require_native().TaskGraph()
    task_store = SQLiteBackgroundTaskStore(db, coordinated=True)
    executor = SimpleNamespace(run=AsyncMock())
    service = AgentOrchestrator(
        executor=executor, task_store=task_store, task_graph=graph
    )
    token = current_session.set(_session())
    try:
        child = await service.spawn_subagent(
            SubagentSpec(task="offline child", notify_policy="silent")
        )
        driver = service._registry.get_by_task(child.task_id).asyncio_task
        await asyncio.gather(driver, return_exceptions=True)
        task = await service.wait_for_task(child.task_id, timeout_seconds=1)
        active = (
            await db.fetch_one("SELECT count(*) FROM coordination_active_children")
        )[0]
        assert graph.get(child.task_id)["status"] == "failed"
        assert not service._registry.all_runs
        executor.run.assert_not_awaited()
        assert task.ended_at and task.status.value == "failed" and active == 0
    finally:
        current_session.reset(token)
        await service.shutdown(timeout=0)


@pytest.mark.parametrize("capacity", [1, 2])
async def test_observer_must_not_exhaust_child_tool_permits(env, session, capacity):
    from nahida_bot.agent.loop import AgentRunResult
    from nahida_bot.agent.orchestration import (
        AgentOrchestrator,
        LocalAgentRunExecutor,
        SQLiteBackgroundTaskStore,
        SubagentSpec,
    )
    from nahida_bot.core.context import current_agent_run
    from nahida_bot.core.task_runtime.native_lane import TurnVerdict
    from nahida_bot.plugins.builtin.tools.agent import AgentTools
    from nahida_bot.plugins.registry import ToolEntry, ToolRegistry
    from nahida_bot.plugins.tool_executor import RegistryToolExecutor
    from tests.test_m4_permits import AuthorizationGate, ToolCall, _batch

    db, _, store = env
    pool = require_native().PermitPool(capacity)
    graph = require_native().TaskGraph()
    registry = ToolRegistry()
    tools = RegistryToolExecutor(registry, permit_pool=pool, coordination_store=store)
    read = AsyncMock(return_value="ok")
    child_outcomes = []
    gate = AuthorizationGate()

    class ChildRunner:
        async def run(self, **kw):
            while not graph.get("parent")["waiting_for"]:
                await asyncio.sleep(0.001)
            outcome = await _batch(tools, gate, ToolCall("child-read", "read"))
            code = (outcome.get("error") or {}).get("code", outcome["status"])
            child_outcomes.append(code)
            return AgentRunResult(
                final_response=code,
                terminal_state="completed" if code == "ok" else "failed",
            )

    service = AgentOrchestrator(
        executor=LocalAgentRunExecutor(ChildRunner()),
        task_store=SQLiteBackgroundTaskStore(db, coordinated=True),
        task_graph=graph,
    )
    handler = AgentTools(SimpleNamespace(orchestration_service=service))
    registry.register(
        ToolEntry(
            "agent_wait", "wait", {"type": "object"}, handler.wait, "builtin-commands"
        )
    )
    registry.register(ToolEntry("read", "read", {"type": "object"}, read, "offline"))
    try:
        async with (
            asyncio.timeout(6),
            service.root_run("sid", "parent", TurnVerdict()) as parent,
        ):
            token = current_agent_run.set(parent)
            try:
                child = await service.spawn_subagent(
                    SubagentSpec(task="offline", notify_policy="silent")
                )
                parent_result = await _batch(
                    tools,
                    gate,
                    ToolCall(
                        "observe",
                        "agent_wait",
                        {"task_id": child.task_id, "timeout_seconds": 3},
                    ),
                )
                assert parent_result["status"] == "ok"
                assert child_outcomes == ["ok"]
                read.assert_awaited_once()
            finally:
                current_agent_run.reset(token)
    finally:
        await service.shutdown(timeout=0)
