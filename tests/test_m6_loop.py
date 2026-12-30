"""B1/T1. Compare observable requests, calls and commits, not just final text."""

import asyncio
import os
import sys
from dataclasses import replace
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from nahida_bot.agent.control import require_agent_native
from nahida_bot.agent.context import ContextBuilder
from nahida_bot.agent.group_reply import TASK_REQUEST
from nahida_bot.agent.loop import AgentLoop, ToolExecutionResult, ToolExecutor
from nahida_bot.agent.orchestration import AgentOrchestrator, OrchestrationConfig
from nahida_bot.agent.providers import (
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderResponse,
    ToolCall,
    ToolDefinition,
)
from nahida_bot.agent.tokenization import CharacterEstimateTokenizer
from nahida_bot.core.config import AgentConfig, AgentRuntimeConfig
from nahida_bot.core.task_runtime.slices import SessionLane, WorkItem
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.scheduler.repository import CronRepository
from tests.test_agent_loop import _QueuedProvider
from tests.test_model_compaction import LargeTools, Provider, builder
from tests.test_scheduler import _job
from tests.test_turn_budget import TOOL, call


@pytest.fixture
def native():
    try:
        return require_agent_native()
    except RuntimeError:
        if os.environ.get("NAHIDA_REQUIRE_M6") == "1":
            raise
        pytest.skip("Build the M6 wheel or require it with NAHIDA_REQUIRE_M6=1")


def test_startup_selection_and_incompatible_module(monkeypatch):
    assert AgentRuntimeConfig().loop_backend == "python"
    with pytest.raises(ValidationError):
        AgentRuntimeConfig(loop_backend="auto")
    for fake in (None, SimpleNamespace(AGENT_API_VERSION=1)):
        monkeypatch.setitem(sys.modules, "nahida_exec_native", fake)
        options = dict(
            provider=_QueuedProvider(),
            context_builder=ContextBuilder(tokenizer=CharacterEstimateTokenizer()),
        )
        AgentLoop(**options)
        with pytest.raises(RuntimeError, match="M6"):
            AgentLoop(**options, loop_backend="rust")


class BarrierTools(ToolExecutor):
    def __init__(self):
        self.ready = asyncio.Event()
        self.entered = []
        self.finished = []
        self.gates = [asyncio.Event() for _ in range(4)]
        self.receipts = [asyncio.Event() for _ in range(4)]

    def parallel_safe(self, call):
        return call.name == "read"

    async def execute(self, call):
        index = int(call.call_id)
        self.entered.append(index)
        if index < 4:
            if len(self.entered) == 4:
                self.ready.set()
            await self.gates[index].wait()
            self.receipts[index].set()
        self.finished.append(index)
        return ToolExecutionResult.success(output=str(index))


TOOLS = [ToolDefinition(name, name, {"type": "object"}) for name in ("read", "write")]


async def batch(backend, order, *, cancel=False):
    tools = BarrierTools()
    provider = _QueuedProvider(
        responses=[
            ProviderResponse(
                "", [ToolCall(str(i), "read" if i < 4 else "write") for i in range(5)]
            ),
            ProviderResponse("ok"),
        ]
    )
    loop = AgentLoop(
        provider=provider,
        tool_executor=tools,
        context_builder=ContextBuilder(tokenizer=CharacterEstimateTokenizer()),
        loop_backend=backend,
    )
    stop = asyncio.Event()
    work = WorkItem(SessionLane(), "actor", ("message",), stop)

    async def run():
        return [
            event
            async for event in loop.run_stream(
                user_message="request",
                system_prompt="sys",
                work=work,
                stop_event=stop,
                tools=TOOLS,
            )
        ]

    async with asyncio.timeout(4):
        task = asyncio.create_task(run())
        try:
            await tools.ready.wait()
            for index in order:
                assert 4 not in tools.entered and provider.calls == 1
                tools.gates[index].set()
                await tools.receipts[index].wait()
            if cancel:
                stop.set()
            events = await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert tools.entered == list(range(4 if cancel else 5))
    assert tools.finished == list(order) + ([] if cancel else [4])
    assert provider.calls == (1 if cancel else 2)
    assert [event.type for event in events].count("tool_end") == 1
    done = events[-1]
    assert done.terminal_state == ("cancelled" if cancel else "completed")
    assert [m.metadata["tool_call_id"] for m in done.tool_messages] == list("01234")
    return events, provider.observed_messages


async def test_each_completion_order_resumes_once_and_stop_blocks_write(native):
    for order in permutations(range(4)):
        assert await batch("rust", order) == await batch("python", order)
    assert await batch("rust", (1, 3), cancel=True) == await batch(
        "python", (1, 3), cancel=True
    )


@pytest.mark.parametrize("backend", ["python", "rust"])
async def test_stop_interrupts_tool_retry_backoff_without_dispatching_again(
    native, backend, monkeypatch
):
    stop = asyncio.Event()
    backoff = asyncio.Event()
    wait_for = asyncio.wait_for

    async def observe_wait(awaitable, timeout):
        if timeout == 60:
            backoff.set()
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr(asyncio, "wait_for", observe_wait)

    class Flaky(ToolExecutor):
        calls = 0

        async def execute(self, tool_call):
            self.calls += 1
            return ToolExecutionResult.error(
                code="busy", message="busy", retryable=True
            )

    tools = Flaky()
    provider = _QueuedProvider(
        responses=[ProviderResponse("", [ToolCall("t", "read")])]
    )
    loop = AgentLoop(
        provider=provider,
        context_builder=ContextBuilder(tokenizer=CharacterEstimateTokenizer()),
        loop_backend=backend,
        tool_executor=tools,
        config=AgentConfig(tool_retry_attempts=2, tool_retry_backoff_seconds=60),
    )
    async with asyncio.timeout(3):
        async with asyncio.TaskGroup() as group:
            task = group.create_task(
                loop.run(
                    user_message="u", system_prompt="s", tools=TOOLS, stop_event=stop
                )
            )
            await backoff.wait()
            stop.set()
    assert task.result().terminal_state == "cancelled"
    assert len(task.result().tool_messages) == 1
    assert provider.calls == tools.calls == 1


@pytest.mark.parametrize("failure", [False, True])
async def test_route_retries_and_terminal_preserve_step_budget(native, failure):
    from tests.test_agent_loop import _RecorderToolExecutor

    async def replay(backend):
        provider = _QueuedProvider(
            responses=[
                ProviderResponse("discard", [ToolCall("route", TASK_REQUEST)]),
                ProviderResponse("", [ToolCall("t", "read")]),
            ],
            failures=[ProviderAuthError()] if failure else [ProviderRateLimitError()],
        )
        executor = _RecorderToolExecutor()
        loop = AgentLoop(
            provider=provider,
            tool_executor=executor,
            context_builder=ContextBuilder(tokenizer=CharacterEstimateTokenizer()),
            loop_backend=backend,
            config=AgentConfig(
                max_steps=1, group_reply_enabled=True, retry_backoff_seconds=0
            ),
        )
        events = [
            e
            async for e in loop.run_stream(
                user_message="u", system_prompt="s", group_reply_first=True, tools=TOOLS
            )
        ]
        assert provider.calls == (1 if failure else 3)
        assert len(executor.calls) == (0 if failure else 1)
        assert events[-1].steps == 1
        assert events[-1].terminal_state == ("failed" if failure else "incomplete")
        return events, provider.observed_messages, provider.observed_tools

    assert await replay("rust") == await replay("python")


@pytest.mark.parametrize("cooldown,cap,attempts", [(2, 3, 1), (0, 2, 2)])
async def test_same_compaction_inputs_across_slices(native, cooldown, cap, attempts):
    async def replay(backend):
        provider = Provider(
            responses=[call(i) for i in range(7)] + [ProviderResponse("ok")]
        )
        loop = AgentLoop(
            provider=provider,
            loop_backend=backend,
            tool_executor=LargeTools(),
            context_builder=builder(
                max_tokens=4000,
                reserved_tokens=0,
                compaction_cooldown_steps=cooldown,
                compaction_max_per_run=cap,
            ),
        )
        work = WorkItem(SessionLane(), "actor", ("message",), asyncio.Event())
        events = [
            e
            async for e in loop.run_stream(
                user_message="u", system_prompt="sys", work=work, tools=[TOOL]
            )
        ]
        assert len(provider.normal) == 8 and len(provider.compactions) == attempts
        assert events[-1].steps == 8 and len(events[-1].tool_messages) == 7
        return events, provider.normal, [entry[0] for entry in provider.compactions]

    assert await replay("rust") == await replay("python")


@pytest.mark.parametrize("promoted", [False, True])
async def test_cancel_queued_or_promoted_child_does_not_lose_slot(native, promoted):
    service = AgentOrchestrator(
        executor=Mock(),
        task_store=Mock(),
        loop_backend="rust",
        config=OrchestrationConfig(subagent_concurrency=1),
    )
    ran = []

    async def run(key):
        async with service._child_slot(key):
            assert key not in service._waiters
            ran.append(key)

    async with asyncio.timeout(2):
        async with service._child_slot("first"):
            second = asyncio.create_task(run("second"))
            third = asyncio.create_task(run("third"))
            await asyncio.sleep(0)
            assert not ran
            if not promoted:
                second.cancel()
                await asyncio.sleep(0)
        if promoted:
            second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        await third
        await run("fourth")
    assert ran == ["third", "fourth"] and not service._waiters


async def test_cron_retains_due_time_exclusions_and_transactional_claims(
    native, tmp_path
):
    db = DatabaseEngine(tmp_path / "claims.db")
    await db.initialize()
    try:
        repo = CronRepository(db, loop_backend="rust")
        now = "2026-12-30T00:00:00+00:00"
        for i in range(6):
            await repo.insert_job(
                _job(job_id=str(i), next_fire_at=f"2026-12-29T00:00:0{i}+00:00")
            )
        await repo.insert_job(
            replace(_job(job_id="later"), next_fire_at="2027-01-01T00:00:00+00:00")
        )

        async def claim():
            return await repo.claim_due_jobs(
                now, limit=2, exclude_job_ids=("0", "2", "2")
            )

        a, b = await asyncio.gather(claim(), claim())
        assert sorted([[j.job_id for j in jobs] for jobs in (a, b)]) == [
            ["1", "3"],
            ["4", "5"],
        ]
        assert not await claim()
        assert await repo.release_claim(a[0])
        (again,) = await claim()
        assert again.next_fire_at == a[0].next_fire_at and again.job_id == a[0].job_id
        assert (await repo.get_job("0")).claimed_at is None
    finally:
        await db.close()
