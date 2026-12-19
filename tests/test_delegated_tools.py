"""Exercise inherited tool restrictions through the real dispatch and child paths."""

from __future__ import annotations

import asyncio
import json
from itertools import combinations, product
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nahida_bot.agent.context import ContextBuilder
from nahida_bot.agent.loop import AgentLoop, AgentRunResult
from nahida_bot.agent.orchestration import (
    AgentOrchestrator,
    LocalAgentRunExecutor,
    SQLiteBackgroundTaskStore,
    SubagentSpec,
)
from nahida_bot.agent.providers import ChatProvider, ProviderResponse, ToolCall
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.context import SessionContext, current_agent_run, current_session
from nahida_bot.core.session_runner import SessionRunner
from nahida_bot.core.tool_scope import ToolScope
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.plugins.builtin.tools.agent import AgentTools
from nahida_bot.plugins.registry import ToolEntry, ToolRegistry
from nahida_bot.plugins.tool_executor import RegistryToolExecutor
from nahida_bot.scheduler.repository import CronRepository
from nahida_bot.scheduler.service import SchedulerService

CRON_TOOLS = {"cron_create", "cron_update", "cron_list", "cron_cancel", "cron_delete"}


def test_a1_delegation_intersects_all_three_tool_policies():
    """Compare all 5,184 pairs to independent per-tool membership checks."""
    tools = ("read", "send", "exec")
    subsets = [
        frozenset(selection)
        for size in range(len(tools) + 1)
        for selection in combinations(tools, size)
    ]
    scopes = [
        ToolScope(allow, deny) for allow, deny in product([None, *subsets], subsets)
    ]

    def visible(scope):
        return {
            tool
            for tool in tools
            if (scope.allowlist is None or tool in scope.allowlist)
            and tool not in scope.denylist
        }

    assert len(scopes) == 72
    for parent, child in product(scopes, repeat=2):
        actual = parent.narrow(allowlist=child.allowlist, denylist=child.denylist)
        assert visible(actual) == visible(parent) & visible(child), (parent, child)


class _Provider(ChatProvider):
    name = "delegation-test"
    tokenizer = None

    def __init__(self):
        self.requested = {}
        self.visible = {}
        self.child_result = {}

    async def _chat_impl(self, *, messages, tools=None, **kwargs):
        run = current_agent_run.get()
        session = run.requester_session_id if run else current_session.get().session_id
        if messages[-1].role == "tool":
            if run:
                self.child_result[session] = json.loads(messages[-1].content)
            return ProviderResponse(content="NO_REPLY")
        self.visible[session, bool(run)] = {t.name for t in tools or ()}
        if run:
            # Request the tool even if absent from the model's definitions.
            call = ToolCall(call_id="child", name="cron_create")
        else:
            call = ToolCall(
                call_id="parent",
                name="agent_spawn",
                arguments={
                    "task": "read",
                    "tool_allowlist": self.requested.get(session, []),
                },
            )
        return ProviderResponse(content="", tool_calls=[call])


@pytest.fixture
async def delegation():
    db = DatabaseEngine(":memory:")
    await db.initialize()
    registry = ToolRegistry()
    provider = _Provider()
    runner = SessionRunner(
        agent_loop=AgentLoop(
            provider=provider,
            context_builder=ContextBuilder(),
            tool_executor=RegistryToolExecutor(registry),
        ),
        tool_registry=registry,
    )
    service = AgentOrchestrator(
        executor=LocalAgentRunExecutor(runner), task_store=SQLiteBackgroundTaskStore(db)
    )
    tools = AgentTools(SimpleNamespace(orchestration_service=service))
    spawn = next(t for t in tools.definitions() if t.name == "agent_spawn")
    registry.register(
        ToolEntry(
            spawn.name, spawn.description, spawn.parameters, spawn.handler, "test"
        )
    )
    handler = AsyncMock(return_value="simulated")
    for name in sorted(CRON_TOOLS | {"workspace_read", "exec", "message"}):
        registry.register(ToolEntry(name, name, {"type": "object"}, handler, "test"))
    try:
        yield runner, provider, service, handler, db
    finally:
        await service.shutdown()
        await db.close()


async def _wait(service, session):
    (task,) = await service.list_tasks(session)
    finished = await service.wait_for_task(task.task_id, timeout_seconds=3)
    assert finished.status.value == "succeeded", finished.error


@pytest.mark.parametrize(
    "requested", [[], ["cron_create", "workspace_read", "message"]]
)
async def test_cron_cannot_regain_tools_via_delegation(delegation, requested):
    runner, provider, service, handler, db = delegation
    scheduler = SchedulerService(CronRepository(db), runner=runner)
    address = ChatAddress.parse("test:private:a")
    job = await scheduler.create_job(
        address=address,
        mode="interval",
        interval_seconds=600,
        prompt="check",
        session_mode="fresh",
        sender_account_key="test:user:a",
    )
    session = f"{job.session_key}:cron:{job.job_id}:fire:1"
    provider.requested[session] = requested
    await scheduler._execute_agent_fire(job)
    await _wait(service, session)
    assert provider.visible[session, False].isdisjoint(CRON_TOOLS)
    expected = {"workspace_read"} if requested else {"workspace_read", "exec"}
    assert provider.visible[session, True] == expected
    assert provider.child_result[session]["error"]["code"] == "tool_not_registered"
    handler.assert_not_awaited()


async def test_concurrent_delegation_respects_parent_and_empty_intersection(delegation):
    runner, provider, service, handler, _ = delegation

    async def run(sid, *, allowed=None, denied=None):
        token = current_session.set(
            SessionContext(platform="test", chat_id=sid, session_id=sid)
        )
        try:
            await runner.run(
                user_message="delegate",
                session_id=sid,
                system_prompt="test",
                tool_allowlist=allowed,
                tool_filter=denied,
            )
            await _wait(service, sid)
        finally:
            current_session.reset(token)

    provider.requested["empty"] = ["exec", "message"]
    provider.requested["normal"] = ["cron_create", "message"]
    await asyncio.gather(
        run(
            "limited",
            allowed={"agent_spawn", "workspace_read", "exec"},
            denied={"exec"},
        ),
        run("empty", allowed={"agent_spawn", "message"}),
        run("normal"),
    )
    assert provider.visible["limited", True] == {"workspace_read"}
    assert provider.visible["empty", True] == set()
    assert provider.visible["normal", True] == {"cron_create"}
    assert provider.child_result["normal"]["status"] == "ok"
    handler.assert_awaited_once()


async def test_cron_scope_covers_direct_delegation_then_resets(delegation):
    """A plugin can request a child even before the parent calls a model."""
    _, provider, service, handler, db = delegation

    async def delegate(**kwargs):
        await service.spawn_subagent(SubagentSpec(task="check"))
        return AgentRunResult(final_response="NO_REPLY", terminal_state="completed")

    scheduler = SchedulerService(
        CronRepository(db), runner=SimpleNamespace(has_agent=True, run=delegate)
    )
    address = ChatAddress.parse("test:private:a")
    job = await scheduler.create_job(
        address=address,
        mode="interval",
        interval_seconds=600,
        prompt="test",
        session_mode="main",
    )
    await scheduler._execute_agent_fire(job)
    await _wait(service, job.session_key)
    assert provider.visible[job.session_key, True].isdisjoint(CRON_TOOLS)
    handler.assert_not_awaited()

    token = current_session.set(
        SessionContext(platform="test", chat_id="b", session_id="next")
    )
    try:
        await delegate()
        await _wait(service, "next")
    finally:
        current_session.reset(token)
    assert CRON_TOOLS <= provider.visible["next", True]
    handler.assert_awaited_once()
