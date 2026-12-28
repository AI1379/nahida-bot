"""A1/R1: compare the native boundary with independent dispatch observations."""

import asyncio
import importlib
import json
import os
from dataclasses import replace
from itertools import combinations, product
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from nahida_bot.agent.context import ContextBuilder
from nahida_bot.agent.loop import AgentLoop
from nahida_bot.agent.providers import ProviderResponse, ToolCall
from nahida_bot.core.authorization_config import AuthorizationConfig
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.context import SessionContext, current_session
from nahida_bot.core.task_runtime.permits import dispatch_context
from nahida_bot.core.task_runtime.slices import SessionLane, WorkItem
from nahida_bot.core.tool_scope import restrict_delegation
from nahida_bot.identity.authorization import AuthorizationGate
from nahida_bot.identity.risk_review import RiskVerdict
from nahida_bot.plugins.registry import ToolEntry, ToolRegistry
from nahida_bot.plugins.tool_executor import RegistryToolExecutor

ACTOR = "test:user:alice"
CHAT = "test:group:123"
FACTS = (ACTOR, True, "read", b"t" * 32, b"a" * 32, 0, "tools", 9)
OPEN = (None, [])


@pytest.fixture
def native():
    try:
        return importlib.import_module("nahida_exec_native").PermitPool(1)
    except (ModuleNotFoundError, AttributeError):
        if os.environ.get("NAHIDA_REQUIRE_M4") == "1":
            raise
        pytest.skip("M4 native extension not installed")


def test_native_all_5184_policy_pairs(native):
    tools = ("read", "send", "exec")
    subsets = [list(s) for n in range(4) for s in combinations(tools, n)]
    scopes = list(product([None, *subsets], subsets))
    assert len(scopes) == 72
    for parent, child in product(scopes, repeat=2):
        for name in tools:
            expected = all(
                (allow is None or name in allow) and name not in deny
                for allow, deny in (parent, child)
            )
            facts = (*FACTS[:2], name, *FACTS[3:])
            try:
                handle = native.issue(facts, parent)
                native.consume(handle, facts, child)
            except PermissionError:
                assert not expected, (parent, child, name)
            else:
                assert expected, (parent, child, name)
                native.release(handle)
            assert native.snapshot == (1, 0, 0)


def test_native_revoke_consume_and_isolation_are_one_shot(native):
    with pytest.raises(PermissionError):
        native.issue((None, *FACTS[1:]), OPEN)
    handle = native.issue(FACTS, OPEN)
    native.revoke(handle)
    with pytest.raises(PermissionError):
        native.revoke(handle)
    with pytest.raises(PermissionError):
        native.consume(handle, FACTS, OPEN)
    lease = native.issue(FACTS, OPEN)
    native.consume(lease, FACTS, OPEN)
    with pytest.raises(PermissionError):
        native.consume(lease, FACTS, OPEN)
    native.quarantine(lease)
    with pytest.raises(PermissionError):
        native.release(lease)
    with pytest.raises(PermissionError):
        native.confirm(lease, handle.epoch, 9)
    with pytest.raises(PermissionError):
        native.confirm(lease, lease.epoch, 10)
    with pytest.raises(BlockingIOError):
        native.issue(FACTS, OPEN)
    assert native.snapshot == (0, 0, 1)
    native.confirm(lease, lease.epoch, 9)
    with pytest.raises(PermissionError):
        native.confirm(lease, lease.epoch, 9)
    assert native.snapshot == (1, 0, 0)


async def test_capacity_is_not_an_authorization_failure(native):
    _, entry, executor = _executor(native)
    occupied = native.issue(FACTS, OPEN)
    result = await executor.execute(ToolCall("x", "read"))
    assert result.error_code == "invocation_capacity"
    entry.handler.assert_not_awaited()
    native.revoke(occupied)
    assert (await executor.execute(ToolCall("y", "read"))).output == "ok"
    assert native.snapshot == (1, 0, 0)


def _executor(pool, name="read", **kwargs):
    registry = ToolRegistry()
    handler = AsyncMock(return_value="ok")
    entry = ToolEntry(name, name, {"type": "object"}, handler, "tools", **kwargs)
    registry.register(entry)
    return registry, entry, RegistryToolExecutor(registry, permit_pool=pool)


@pytest.fixture
def session():
    ctx = SessionContext(
        "test",
        "123",
        "sid",
        chat_address=ChatAddress.parse(CHAT),
        sender_account_key="test:user:alias",
        authenticated_account_key=ACTOR,
    )
    token = current_session.set(ctx)
    try:
        yield ctx
    finally:
        current_session.reset(token)


@pytest.mark.parametrize("change", ["actor", "route", "revision", "deny", "empty"])
async def test_native_rechecks_latest_batch_facts(native, session, change):
    _, entry, executor = _executor(native)
    work = WorkItem(SessionLane(), ACTOR, (), asyncio.Event())
    call = ToolCall("1", "read")
    with dispatch_context(work, 0, ACTOR, CHAT, None, [call]), executor.batch_scope():
        if change == "actor":
            current_session.set(replace(session, authenticated_account_key="other"))
        if change == "route":
            current_session.set(replace(session, reply_route="other"))
        if change == "revision":
            work.revision += 1
        with restrict_delegation(
            allowlist=frozenset() if change == "empty" else None,
            denylist=frozenset({"read"}) if change == "deny" else frozenset(),
        ):
            result = await executor.execute(call)
    assert result.error_code == "not_authorized"
    entry.handler.assert_not_awaited()
    assert native.snapshot == (1, 0, 0)


async def test_native_cancel_releases_handler_after_unwind(native):
    _, entry, executor = _executor(native)
    started = asyncio.Event()

    async def wait():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            assert native.snapshot == (0, 1, 0)

    entry.handler.side_effect = wait
    task = asyncio.create_task(executor.execute(ToolCall("1", "read")))
    try:
        await asyncio.wait_for(started.wait(), 3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert native.snapshot == (1, 0, 0)


async def _batch(executor, gate, call, actor=ACTOR):
    loop = AgentLoop(
        provider=Mock(),
        context_builder=ContextBuilder(),
        tool_executor=executor,
        authorization=gate,
    )
    (result,) = await loop._execute_tools(
        response=ProviderResponse(content=None, tool_calls=[call]),
        tools=executor.definitions(),
        sender_account_key=actor,
        chat_address=CHAT,
    )
    return json.loads(result.content)


@pytest.mark.parametrize(
    "change", ["arguments", "unregister", "same_owner", "other_owner", "same_object"]
)
async def test_review_does_not_authorize_replacement_or_new_arguments(session, change):
    pool = Mock()
    registry, entry, executor = _executor(pool, "exec", requires_admin=True)
    call = ToolCall("1", "exec", {"command": "original"})
    replacement = AsyncMock(return_value="unexpected")

    async def review(request):
        assert request.arguments == {"command": "original"}
        if change == "arguments":
            call.arguments["command"] = "changed"
        else:
            registry.unregister("exec")
            if change == "same_object":
                registry.register(entry)
            elif change != "unregister":
                plugin = "other" if change == "other_owner" else entry.plugin_id
                registry.register(replace(entry, handler=replacement, plugin_id=plugin))
        return RiskVerdict(verdict="allow", reason="ok", evidence="reviewed")

    gate = AuthorizationGate(
        policy=AuthorizationConfig(mode="relaxed"),
        reviewer=SimpleNamespace(review=AsyncMock(side_effect=review)),
    )
    result = await _batch(executor, gate, call)
    gate.reviewer.review.assert_awaited_once()
    assert result["error"]["code"] == "not_authorized"
    entry.handler.assert_not_awaited()
    replacement.assert_not_awaited()
    pool.consume.assert_not_called()
    if change != "arguments":
        pool.revoke.assert_called_once_with(pool.issue.return_value)


async def test_policy_revocation_while_writing_prevents_handler(
    native, session, tmp_path, monkeypatch
):
    from nahida_bot.core.context import AgentRunContext, current_agent_run
    from nahida_bot.db.engine import DatabaseEngine
    from nahida_bot.db.repositories.coordination import CoordinationStore

    db = DatabaseEngine(tmp_path / "revoked.db")
    await db.initialize()
    store = CoordinationStore(db)
    _, entry, executor = _executor(native, "exec", requires_admin=True)
    executor._store = store
    token = current_agent_run.set(AgentRunContext("run", "sid", "sid", task_id="task"))
    review = AsyncMock(
        return_value=RiskVerdict(verdict="allow", reason="ok", evidence="reviewed")
    )
    gate = AuthorizationGate(
        policy=AuthorizationConfig(mode="relaxed"),
        reviewer=SimpleNamespace(review=review),
    )
    begin = store.begin_effect

    async def revoke(**kwargs):
        record = await begin(**kwargs)
        gate.policy = AuthorizationConfig(mode="standard")
        return record

    monkeypatch.setattr(store, "begin_effect", revoke)
    try:
        result = await _batch(
            executor, gate, ToolCall("id", "exec", {"command": "test"})
        )
        assert result["error"]["code"] == "not_authorized"
        review.assert_awaited_once()
        entry.handler.assert_not_awaited()
        assert native.snapshot == (1, 0, 0)
        assert (await db.fetch_one("SELECT state FROM coordination_effects"))[
            0
        ] == "unstarted"
    finally:
        current_agent_run.reset(token)
        await db.close()


async def test_loop_injects_only_trusted_scope_and_binds_real_actor(session):
    pool = Mock()
    _, entry, executor = _executor(pool, scope="chat_domain")
    call = ToolCall("1", "read", {"allowed_chats": ["spoof"]})
    result = await _batch(executor, AuthorizationGate(), call)
    assert result["output"] == "ok"
    entry.handler.assert_awaited_once_with(allowed_chats=[CHAT])
    facts, parent = pool.issue.call_args.args
    assert facts[0] == ACTOR and facts[2] == "read"
    assert parent == (["read"], [])
    pool.consume.assert_called_once_with(pool.issue.return_value, facts, parent)
    pool.release.assert_called_once_with(pool.issue.return_value)


async def test_gate_cannot_substitute_alias_for_authenticated_actor(session):
    pool = Mock()
    _, entry, executor = _executor(pool, "exec")
    alias = session.sender_account_key
    gate = AuthorizationGate(frozenset({alias}))
    result = await _batch(executor, gate, ToolCall("1", "exec"), actor=alias)
    assert result["error"]["code"] == "not_authorized"
    pool.issue.assert_not_called()
    entry.handler.assert_not_awaited()


async def test_handler_cannot_consume_sibling_call_or_reuse_closed_batch(session):
    pool = Mock()
    registry, entry, executor = _executor(pool)
    first, second = ToolCall("1", "read"), ToolCall("2", "exec")
    privileged = AsyncMock(return_value="allowed")
    registry.register(replace(entry, name="exec", handler=privileged))

    async def reenter():
        assert (await executor.execute(second)).error_code == "not_authorized"
        return "ok"

    entry.handler.side_effect = reenter
    with (
        dispatch_context(None, 0, ACTOR, CHAT, None, [first, second], True),
        executor.batch_scope(),
    ):
        assert (await executor.execute(first)).output == "ok"
        privileged.assert_not_awaited()
        assert (await executor.execute(second)).output == "allowed"
        late = asyncio.create_task(executor.execute(second))
    assert (await late).error_code == "not_authorized"
    privileged.assert_awaited_once()
    assert pool.release.call_count == 2


@pytest.mark.parametrize("mode", ["standard", "relaxed", "unsafe"])
async def test_native_uses_existing_gate_once(native, session, mode):
    _, entry, executor = _executor(native, "exec", requires_admin=True)
    review = AsyncMock(
        return_value=RiskVerdict(verdict="allow", reason="ok", evidence="ok")
    )
    gate = AuthorizationGate(
        policy=AuthorizationConfig(mode=mode), reviewer=SimpleNamespace(review=review)
    )
    result = await _batch(executor, gate, ToolCall("1", "exec"))
    assert (result["status"] == "ok") == (mode != "standard")
    assert entry.handler.await_count == int(mode != "standard")
    assert review.await_count == int(mode == "relaxed")
    assert native.snapshot == (1, 0, 0)


async def test_durable_tool_slot_ignores_model_call_id_and_rechecks_after_commit(
    native, session, tmp_path, monkeypatch
):
    from nahida_bot.core.context import AgentRunContext, current_agent_run
    from nahida_bot.db.engine import DatabaseEngine
    from nahida_bot.db.repositories.coordination import CoordinationStore

    db = DatabaseEngine(tmp_path / "commands.db")
    await db.initialize()
    store = CoordinationStore(db)
    registry, entry, executor = _executor(native)
    executor._store = store
    token = current_agent_run.set(AgentRunContext("run", "sid", "sid", task_id="task"))
    try:
        gate = AuthorizationGate()
        call = ToolCall("provider-id", "read", {"value": "private-input"})
        assert (await _batch(executor, gate, call))["status"] == "ok"
        for duplicate in (call, ToolCall("new-id", "read", {"value": "rebound"})):
            denied = await _batch(executor, gate, duplicate)
            assert denied["error"]["code"] == "operation_not_replayable"
        entry.handler.assert_awaited_once()
        current_agent_run.set(
            AgentRunContext("other", "sid", "sid", task_id="other-task")
        )
        begin = store.begin_effect

        async def swap(**kwargs):
            record = await begin(**kwargs)
            registry.unregister("read")
            registry.register(replace(entry, handler=AsyncMock()))
            return record

        monkeypatch.setattr(store, "begin_effect", swap)
        denied = await _batch(executor, gate, call)
        assert denied["error"]["code"] == "not_authorized"
        registry.get("read").handler.assert_not_awaited()
        rows = [
            dict(row)
            for row in await db.fetch_all("SELECT * FROM coordination_effects")
        ]
        assert sorted(row["state"] for row in rows) == ["confirmed", "unstarted"]
        assert "private-input" not in str(rows)
        assert native.snapshot == (1, 0, 0)
    finally:
        current_agent_run.reset(token)
        await db.close()
