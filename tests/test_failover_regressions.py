"""End-to-end model routing with offline providers, including the M6 driver."""

import asyncio
import os
from unittest.mock import AsyncMock

import pytest

from nahida_bot.agent.context import ContextMessage
from nahida_bot.agent.control import require_agent_native
from nahida_bot.agent.loop import (
    AgentLoop,
    AgentLoopConfig,
    ToolExecutor,
    ToolExecutionResult,
)
from nahida_bot.agent.memory.models import ConversationTurn
from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
from nahida_bot.agent.motion_planner import LLMMotionPlanner
from nahida_bot.agent.tokenization import CharacterEstimateTokenizer
from nahida_bot.agent.providers import (
    ModelCapabilities,
    ProviderRateLimitError,
    ProviderResponse,
    ProviderTransportError,
    ProviderBadResponseError,
    ToolCall,
    ToolDefinition,
)
from nahida_bot.agent.providers.manager import ProviderManager
from nahida_bot.agent.providers.router import ModelRouter
from nahida_bot.core.authorization_config import RiskReviewConfig
from nahida_bot.core.session_runner import SessionRunner
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.identity.risk_review import (
    ModelRiskReviewer,
    RiskReviewRequest,
    RiskReviewUnavailable,
)
from nahida_bot.scheduler.models import SchedulerConfig
from nahida_bot.scheduler.repository import CronRepository
from nahida_bot.scheduler.service import SchedulerService
from tests.test_model_compaction import LargeTools, Provider, builder
from tests.test_model_failover import _FakeClock, _ScriptedProvider, _slot
from tests.test_model_override import _FakeMemoryStore


@pytest.fixture(params=["python", "rust"])
def backend(request):
    if request.param == "rust":
        try:
            require_agent_native()
        except RuntimeError:
            if os.environ.get("NAHIDA_REQUIRE_M6") == "1":
                raise
            pytest.skip("M6 native module is not installed")
    return request.param


class Echo(ToolExecutor):
    async def execute(self, tool_call):
        return ToolExecutionResult.success(output=tool_call.call_id)


TOOLS = [ToolDefinition("echo", "echo", {"type": "object"})]


def route(name, *outcomes, tags=("primary",), **caps):
    model = f"m{name}"
    provider = _ScriptedProvider(name, model, list(outcomes))
    provider._tokenizer = CharacterEstimateTokenizer()
    return _slot(
        name,
        [model],
        provider=provider,
        tags={model: list(tags)} if tags else {},
        caps={model: ModelCapabilities(**caps)},
    )


def setup_loop(backend, *slots, retry=2, executor=None):
    clock = _FakeClock()
    router = ModelRouter(ProviderManager(list(slots)), clock=clock)
    loop = AgentLoop(
        provider=slots[0].provider,
        context_builder=slots[0].context_builder,
        loop_backend=backend,
        tool_executor=executor or Echo(),
        config=AgentLoopConfig(retry_attempts=retry, retry_backoff_seconds=0),
    )
    kwargs = dict(
        user_message="hello",
        system_prompt="sys",
        tools=TOOLS,
        provider_id=slots[0].id,
        model_router=router,
        failover_candidates=router.resolve_failover_chain(slots[0]),
    )
    return loop, kwargs, clock


def ask_tool(i):
    return ProviderResponse(
        "",
        [ToolCall(str(i), "echo")],
        reasoning_content="thought",
        reasoning_signature=f"sig{i}",
        has_redacted_thinking=True,
    )


async def test_signature_projection_survives_more_tools_and_replay(backend):
    a = route("A", ask_tool(1), ProviderRateLimitError())
    b = route("B", ask_tool(2), ProviderResponse("ok"))
    loop, kw, _ = setup_loop(backend, a, b)
    result = await loop.run(**kw)
    assert result.final_response == "ok"
    first, second = b.provider.calls
    assert not any(
        m.reasoning_signature or m.has_redacted_thinking for m in first["messages"]
    )
    assistants = [m for m in second["messages"] if m.role == "assistant"]
    assert [(m.reasoning_signature, m.has_redacted_thinking) for m in assistants] == [
        (None, False),
        ("sig2", True),
    ]
    assert [m.reasoning_signature for m in result.assistant_messages[:2]] == [
        "sig1",
        "sig2",
    ]
    replay = await loop.run(**kw, history_messages=result.ordered_transcript)
    assert not replay.error
    assert [
        m.reasoning_signature
        for m in b.provider.calls[-1]["messages"]
        if m.reasoning_signature
    ] == ["sig2"]


@pytest.mark.parametrize(
    "pinned", ["compound", "provider", "session", "session-default"]
)
async def test_explicit_primary_never_changes_provider(backend, pinned):
    a = route("A", ProviderRateLimitError())
    b = route("B")
    pm = ProviderManager([a, b])
    router = ModelRouter(pm)
    meta = {"provider_id": "A", "model": "mA"} if pinned.startswith("session") else {}
    if pinned == "session-default":
        router.record_failure("A", "mA", ProviderRateLimitError())
    loop, _, _ = setup_loop(backend, a, b)
    runner = SessionRunner(
        agent_loop=loop,
        memory_store=_FakeMemoryStore(meta),
        provider_manager=pm,
        model_router=router,
    )
    kw = (
        {"model": "A/mA"}
        if pinned == "compound"
        else {"provider_id": "A"}
        if pinned == "provider"
        else {}
    )
    result = await runner.run(
        user_message="hi", system_prompt="sys", session_id="s", **kw
    )
    assert result.error == "provider_rate_limited"
    assert len(a.provider.calls) == (0 if pinned == "session-default" else 1)
    assert not b.provider.calls


async def test_skipped_default_uses_live_slots_and_ignores_untagged(backend):
    a, spare, b = (
        route("A", ProviderRateLimitError()),
        route("spare", tags=()),
        route("B", ProviderResponse("ok")),
    )
    pm = ProviderManager([a, spare, b], default_id="missing")
    router = ModelRouter(pm)
    loop, _, _ = setup_loop(backend, a, spare, b)
    runner = SessionRunner(agent_loop=loop, provider_manager=pm, model_router=router)
    result = await runner.run(user_message="hi", system_prompt="sys", session_id="s")
    assert result.final_response == "ok"
    assert router.is_cooling_down("A", "mA")
    assert not spare.provider.calls
    assert [m.slot.id for m in router.resolve_failover_chain(spare)] == ["spare"]


async def test_cooldown_suppresses_spare_retries_and_cached_routes(backend):
    a = route(
        "A",
        ProviderRateLimitError(retry_after_seconds=900),
        ProviderResponse("recovered"),
    )
    loop, kw, clock = setup_loop(backend, a)
    assert (await loop.run(**kw)).error == "provider_rate_limited"
    clock.advance(899)
    assert (await loop.run(**kw)).error == "provider_rate_limited"
    assert len(a.provider.calls) == 1
    clock.advance(1)
    assert (await loop.run(**kw)).final_response == "recovered"


async def test_timeout_skips_text_only_tool_incompatible_route(backend):
    a, b, c = (
        route("A", TimeoutError()),
        route("B", tool_calling=False),
        route("C", ProviderResponse("ok")),
    )
    loop, kw, _ = setup_loop(backend, a, b, c, retry=1)
    result = await loop.run(**kw, stop_event=asyncio.Event())
    assert result.final_response == "ok" and not b.provider.calls
    assert kw["model_router"].is_cooling_down("A", "mA")
    a = route("A", TimeoutError())
    loop, kw, _ = setup_loop(backend, a, c, retry=0)
    assert (await loop.run(**kw)).error == "provider_timeout"
    assert len(c.provider.calls) == 1


def test_only_transient_errors_can_reserve_one_early_probe():
    clock = _FakeClock()
    a, b = route("A"), route("B")
    router = ModelRouter(ProviderManager([a, b]), clock=clock)
    routes = router.resolve_candidates("primary")
    router.record_failure("A", "mA", ProviderTransportError())
    router.record_failure(
        "B", "mB", ProviderBadResponseError("balance", status_code=402)
    )
    assert not router.ready_candidates(routes, foreground=True)
    clock.advance(5)
    assert not router.ready_candidates(routes)
    assert router.ready_candidates(routes, foreground=True) == routes[:1]
    assert not router.ready_candidates(routes, foreground=True)
    router.clear_cooldowns("B")
    assert router.ready_candidates(routes) == routes[1:]


async def test_backup_rebuilds_first_and_following_prompts_with_tool_reserve(backend):
    a = route("A", ProviderRateLimitError())
    b = route("B", ask_tool(1), ProviderResponse("done"), context_window=4096)
    loop, kw, _ = setup_loop(backend, a, b)
    old = ContextMessage(role="user", content="word " * 9500, source="history")
    result = await loop.run(**kw, history_messages=[old])
    assert result.final_response == "done"
    assert old in a.provider.calls[0]["messages"]
    base = b.context_builder.for_run(b.provider, TOOLS)
    assert base.budget.tool_tokens > 0
    for call in b.provider.calls:
        assert old not in call["messages"]
        assert base._estimate_tokens(call["messages"]) + base.budget.tool_tokens <= 4096
    assert b.context_builder.budget.tool_tokens == 0


async def test_compactor_uses_adopted_model(backend):
    a = route("A", ProviderRateLimitError())
    b = _slot(
        "B",
        ["mB"],
        provider=Provider(responses=[ask_tool(1), ask_tool(2), ProviderResponse("ok")]),
        tags={"mB": ["primary"]},
    )
    b.context_builder = builder(max_tokens=4000, reserved_tokens=0)
    loop, kw, _ = setup_loop(backend, a, b, executor=LargeTools())
    assert (await loop.run(**kw, model="mA")).final_response == "ok"
    assert [item[2] for item in b.provider.compactions] == ["mB"]


async def test_dreaming_defers_unattempted_sessions_while_all_cooling():
    clock = _FakeClock()
    a, b = [
        route(pid, ProviderRateLimitError(retry_after_seconds=90), tags=("memory",))
        for pid in ("A", "B")
    ]
    pm = ProviderManager([a, b])
    engine = DatabaseEngine(":memory:")
    await engine.initialize()
    try:
        store = SQLiteMemoryStore(engine)
        sessions = [f"milky:group:{i}" for i in range(1, 16)]
        for session in sessions:
            await store.ensure_session(session, workspace_id="default")
            await store.append_turn(
                session,
                ConversationTurn(role="user", content="hi", source="user_input"),
            )
        runner = SessionRunner(
            memory_store=store,
            provider_manager=pm,
            model_router=ModelRouter(pm, clock=clock),
        )
        service = SchedulerService(
            CronRepository(engine), runner=runner, config=SchedulerConfig()
        )
        await service._run_memory_dreaming_once()
        await service._run_memory_dreaming_once()
        assert [len(s.provider.calls) for s in (a, b)] == [1, 1]
        metas = [await store.get_session_meta(session) for session in sessions]
        assert sum(bool(meta.get("memory_dream_error")) for meta in metas) == 1
        assert not any(meta.get("memory_dream_last_turn_id") for meta in metas)
        clock.advance(90)
        await service._run_memory_dreaming_once()
        assert len(a.provider.calls) > 1
    finally:
        await engine.close()


@pytest.mark.parametrize("task", ["review", "motion"])
async def test_timeout_is_shared_across_candidates(task):
    a, b = [route(name, tags=("cheap",)) for name in ("A", "B")]
    router = ModelRouter(ProviderManager([a, b]))

    async def blocked(**kwargs):
        await asyncio.Event().wait()

    a.provider.chat = AsyncMock(side_effect=blocked)
    if task == "review":
        review = ModelRiskReviewer(router, RiskReviewConfig(timeout_seconds=0.05))
        with pytest.raises(RiskReviewUnavailable):
            await review.review(RiskReviewRequest(tool_name="test", arguments={}))
    else:
        planner = LLMMotionPlanner(router, timeout_seconds=1)
        assert await planner.plan("test") is None
    assert a.provider.chat.await_count == 1
    assert not b.provider.calls


async def test_late_success_does_not_erase_concurrent_retry_after():
    clock = _FakeClock()
    router = ModelRouter(ProviderManager([route("A")]), clock=clock)
    routes = router.resolve_candidates("primary")
    started, done = asyncio.Event(), asyncio.Event()

    async def slow(candidate):
        started.set()
        await done.wait()
        return "ok"

    pending = asyncio.create_task(router.run_with_failover(routes, slow))
    await started.wait()
    router.record_failure("A", "mA", ProviderTransportError())
    router.record_failure("A", "mA", ProviderRateLimitError(retry_after_seconds=20))
    done.set()
    assert (await pending)[0] == "ok"
    clock.advance(6)
    assert not router.ready_candidates(routes, foreground=True)
    with pytest.raises(ProviderRateLimitError):
        await router.run_with_failover(routes, slow)
    clock.advance(25)
    assert router.ready_candidates(routes) == routes
