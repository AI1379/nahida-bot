"""Tests for tag-based automatic model failover, cooldowns, and cross-surface wiring."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nahida_bot.agent.context import ContextBuilder, ContextMessage, ContextPart
from nahida_bot.agent.tokenization import O200kTokenizer, Tokenizer
from nahida_bot.agent.loop import AgentLoop, AgentLoopConfig
from nahida_bot.agent.motion_planner import LLMMotionPlanner
from nahida_bot.agent.providers.base import (
    ChatProvider,
    ModelCapabilities,
    ProviderResponse,
    ToolCall,
    ToolDefinition,
)
from nahida_bot.agent.providers.errors import (
    ProviderAuthError,
    ProviderBadResponseError,
    ProviderInputRejectedError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderTransportError,
    failover_cooldown_seconds,
    is_failover_eligible_error,
    is_provider_wide_error,
)
from nahida_bot.agent.providers.manager import ProviderManager, ProviderSlot
from nahida_bot.agent.providers.router import ModelRouter
from nahida_bot.core.authorization_config import RiskReviewConfig
from nahida_bot.core.config import load_settings
from nahida_bot.identity.risk_review import ModelRiskReviewer, RiskReviewRequest


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ScriptedProvider(ChatProvider):
    """Minimal ChatProvider with scripted responses or exceptions per call."""

    def __init__(
        self,
        name: str,
        model: str,
        outcomes: list[ProviderResponse | Exception] | None = None,
    ) -> None:
        self.name = name
        self.model = model
        self.api_family = name
        self._tokenizer = O200kTokenizer()
        self._outcomes = list(outcomes or [])
        self.calls: list[dict[str, Any]] = []

    @property
    def tokenizer(self) -> Tokenizer:
        return self._tokenizer

    async def _chat_impl(
        self,
        messages: list[ContextMessage],
        tools: list[ToolDefinition] | None = None,
        *,
        model: str | None = None,
        timeout_seconds: float | None = None,
        **kwargs: Any,
    ) -> ProviderResponse:
        self.calls.append(
            {
                "messages": list(messages),
                "tools": tools,
                "model": model,
                "timeout_seconds": timeout_seconds,
                "kwargs": kwargs,
            }
        )
        if not self._outcomes:
            return ProviderResponse(content=f"ok:{self.name}:{model or self.model}")
        nxt = self._outcomes.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _slot(
    slot_id: str,
    models: list[str],
    *,
    provider: ChatProvider | None = None,
    tags: dict[str, list[str]] | None = None,
    caps: dict[str, ModelCapabilities] | None = None,
) -> ProviderSlot:
    prov = provider or _ScriptedProvider(slot_id, models[0])
    resolved_caps = {m: (caps or {}).get(m, ModelCapabilities()) for m in models}
    return ProviderSlot(
        id=slot_id,
        provider=prov,
        context_builder=ContextBuilder(provider=prov),
        default_model=models[0],
        available_models=models,
        capabilities_by_model=resolved_caps,
        tags_by_model=tags or {},
    )


class TestFailoverErrorClassification:
    def test_eligible_and_provider_wide_classification(self) -> None:
        assert is_failover_eligible_error(ProviderRateLimitError())
        assert is_failover_eligible_error(ProviderTimeoutError())
        assert is_failover_eligible_error(ProviderTransportError())
        assert is_failover_eligible_error(ProviderAuthError())
        assert is_failover_eligible_error(TimeoutError())
        assert is_failover_eligible_error(
            ProviderBadResponseError("insufficient balance", status_code=402)
        )
        assert not is_failover_eligible_error(ProviderInputRejectedError())
        assert not is_failover_eligible_error(
            ProviderBadResponseError("bad request", status_code=400)
        )
        assert not is_failover_eligible_error(ValueError("bug"))

        assert is_provider_wide_error(ProviderAuthError())
        assert is_provider_wide_error(
            ProviderBadResponseError("insufficient balance", status_code=402)
        )
        assert not is_provider_wide_error(ProviderRateLimitError())

    def test_cooldown_durations_and_retry_after_bounds(self) -> None:
        assert failover_cooldown_seconds(ProviderRateLimitError()) == 60.0
        assert (
            failover_cooldown_seconds(ProviderRateLimitError(retry_after_seconds=25.0))
            == 25.0
        )
        assert (
            failover_cooldown_seconds(ProviderRateLimitError(retry_after_seconds=2.0))
            == 10.0
        )
        assert (
            failover_cooldown_seconds(ProviderRateLimitError(retry_after_seconds=900.0))
            == 900.0
        )
        assert (
            failover_cooldown_seconds(
                ProviderBadResponseError("balance", status_code=402)
            )
            == 300.0
        )
        assert failover_cooldown_seconds(ProviderTimeoutError()) == 30.0
        assert failover_cooldown_seconds(ProviderInputRejectedError()) == 0.0


class TestModelRouterFailoverAndCooldown:
    def test_resolve_candidates_preserves_declaration_order_and_skips_cooling(
        self,
    ) -> None:
        clock = _FakeClock()
        s_zai = _slot("zai", ["glm-5.3-flash"], tags={"glm-5.3-flash": ["cheap"]})
        s_mm = _slot(
            "minimax", ["MiniMax-M3.1-Flash"], tags={"MiniMax-M3.1-Flash": ["cheap"]}
        )
        router = ModelRouter(ProviderManager([s_zai, s_mm]), clock=clock)

        initial = router.resolve_candidates("cheap")
        assert [(c.slot.id, c.effective_model) for c in initial] == [
            ("zai", "glm-5.3-flash"),
            ("minimax", "MiniMax-M3.1-Flash"),
        ]

        # Put zai in 60s cooldown via 429
        router.record_failure("zai", "glm-5.3-flash", ProviderRateLimitError())
        cooling = router.resolve_candidates("cheap")
        assert [(c.slot.id, c.effective_model) for c in cooling] == [
            ("minimax", "MiniMax-M3.1-Flash"),
            ("zai", "glm-5.3-flash"),
        ]
        # Single-shot resolve() also routes around the cooling candidate
        first = router.resolve("cheap")
        assert first is not None and first.slot.id == "minimax"

        # After cooldown expires, zai automatically returns to first priority
        clock.advance(61.0)
        recovered = router.resolve_candidates("cheap")
        assert [(c.slot.id, c.effective_model) for c in recovered] == [
            ("zai", "glm-5.3-flash"),
            ("minimax", "MiniMax-M3.1-Flash"),
        ]

    def test_all_candidates_cooling_prefers_earliest_expiry(self) -> None:
        clock = _FakeClock()
        s_a = _slot("a", ["m-a"], tags={"m-a": ["cheap"]})
        s_b = _slot("b", ["m-b"], tags={"m-b": ["cheap"]})
        router = ModelRouter(ProviderManager([s_a, s_b]), clock=clock)

        router.record_failure(
            "a", "m-a", ProviderRateLimitError(retry_after_seconds=90.0)
        )
        router.record_failure("b", "m-b", ProviderTimeoutError())  # 30s
        ordered = router.resolve_candidates("cheap")
        assert [c.slot.id for c in ordered] == ["b", "a"]

    def test_provider_wide_402_cools_all_models_on_same_provider(self) -> None:
        clock = _FakeClock()
        s_sf = _slot(
            "siliconflow",
            ["qwen-vision", "glm-5"],
            tags={"qwen-vision": ["vision"], "glm-5": ["vision"]},
        )
        s_zai = _slot("zai", ["glm-5.3-flash"], tags={"glm-5.3-flash": ["vision"]})
        router = ModelRouter(ProviderManager([s_sf, s_zai]), clock=clock)

        router.record_failure(
            "siliconflow",
            "qwen-vision",
            ProviderBadResponseError("insufficient balance", status_code=402),
        )
        assert router.is_cooling_down("siliconflow", "qwen-vision")
        assert router.is_cooling_down("siliconflow", "glm-5")
        ordered = router.resolve_candidates("vision")
        assert ordered[0].slot.id == "zai"

        router.clear_cooldowns("siliconflow")
        assert not router.is_cooling_down("siliconflow", "qwen-vision")

    @pytest.mark.asyncio
    async def test_run_with_failover_switches_on_429_and_not_on_policy_rejection(
        self,
    ) -> None:
        clock = _FakeClock()
        p_zai = _ScriptedProvider(
            "zai", "glm-5.3-flash", [ProviderRateLimitError("limit")]
        )
        p_mm = _ScriptedProvider(
            "minimax", "MiniMax-M3.1-Flash", [ProviderResponse(content="from-minimax")]
        )
        router = ModelRouter(
            ProviderManager(
                [
                    _slot(
                        "zai",
                        ["glm-5.3-flash"],
                        provider=p_zai,
                        tags={"glm-5.3-flash": ["cheap"]},
                    ),
                    _slot(
                        "minimax",
                        ["MiniMax-M3.1-Flash"],
                        provider=p_mm,
                        tags={"MiniMax-M3.1-Flash": ["cheap"]},
                    ),
                ]
            ),
            clock=clock,
        )

        candidates = router.resolve_candidates("cheap")
        resp, used = await router.run_with_failover(
            candidates,
            lambda c: c.slot.provider.chat(messages=[], model=c.effective_model),
            task="test_cheap",
        )
        assert resp.content == "from-minimax"
        assert used.slot.id == "minimax"
        assert router.is_cooling_down("zai", "glm-5.3-flash")
        assert not router.is_cooling_down("minimax", "MiniMax-M3.1-Flash")

        # Content policy rejection (1026) must NOT fail over or cool down
        p_policy = _ScriptedProvider(
            "zai", "glm-5.3-flash", [ProviderInputRejectedError()]
        )
        p_backup = _ScriptedProvider("minimax", "MiniMax-M3.1-Flash")
        router2 = ModelRouter(
            ProviderManager(
                [
                    _slot(
                        "zai",
                        ["glm-5.3-flash"],
                        provider=p_policy,
                        tags={"glm-5.3-flash": ["memory"]},
                    ),
                    _slot(
                        "minimax",
                        ["MiniMax-M3.1-Flash"],
                        provider=p_backup,
                        tags={"MiniMax-M3.1-Flash": ["memory"]},
                    ),
                ]
            ),
            clock=clock,
        )
        with pytest.raises(ProviderInputRejectedError):
            await router2.run_with_failover(
                router2.resolve_candidates("memory"),
                lambda c: c.slot.provider.chat(messages=[], model=c.effective_model),
                task="memory_dreaming",
            )
        assert len(p_backup.calls) == 0
        assert not router2.is_cooling_down("zai", "glm-5.3-flash")

    def test_resolve_failover_chain_filters_vision_and_respects_non_primary(
        self,
    ) -> None:
        s_ds = _slot(
            "deepseek-main",
            ["deepseek-flash", "deepseek-v4-pro"],
            tags={"deepseek-flash": ["primary"], "deepseek-v4-pro": ["primary"]},
            caps={"deepseek-flash": ModelCapabilities(image_input=True)},
        )
        s_zai = _slot(
            "zai",
            ["glm-5.3-flash"],
            tags={"glm-5.3-flash": ["primary", "vision"]},
            caps={"glm-5.3-flash": ModelCapabilities(image_input=True)},
        )
        s_sf = _slot("siliconflow", ["Pro/zai-org/GLM-5"], tags={})
        router = ModelRouter(
            ProviderManager([s_ds, s_zai, s_sf], default_id="deepseek-main")
        )

        vision_chain = router.resolve_failover_chain(
            s_ds, "deepseek-flash", tag="primary", require_vision=True
        )
        assert [(c.slot.id, c.effective_model) for c in vision_chain] == [
            ("deepseek-main", "deepseek-flash"),
            ("zai", "glm-5.3-flash"),
        ]

        # Non-primary tagged model stays pinned
        s_only_cheap = _slot("other", ["cheap-only"], tags={"cheap-only": ["cheap"]})
        router2 = ModelRouter(
            ProviderManager([s_ds, s_only_cheap], default_id="deepseek-main")
        )
        pinned = router2.resolve_failover_chain(
            s_only_cheap, "cheap-only", tag="primary"
        )
        assert [(c.slot.id, c.effective_model) for c in pinned] == [
            ("other", "cheap-only")
        ]


class TestAgentLoopFailover:
    @pytest.mark.asyncio
    async def test_loop_fails_over_immediately_on_429_and_stays_sticky_for_turn(
        self,
    ) -> None:
        clock = _FakeClock()
        p_ds = _ScriptedProvider(
            "deepseek-main", "deepseek-flash", [ProviderRateLimitError("429")]
        )
        p_zai = _ScriptedProvider(
            "zai",
            "glm-5.3-flash",
            [
                ProviderResponse(
                    content="checking",
                    tool_calls=[ToolCall(call_id="c1", name="echo", arguments={})],
                ),
                ProviderResponse(content="done via zai"),
            ],
        )
        s_ds = _slot(
            "deepseek-main",
            ["deepseek-flash"],
            provider=p_ds,
            tags={"deepseek-flash": ["primary"]},
        )
        s_zai = _slot(
            "zai",
            ["glm-5.3-flash"],
            provider=p_zai,
            tags={"glm-5.3-flash": ["primary"]},
        )
        router = ModelRouter(
            ProviderManager([s_ds, s_zai], default_id="deepseek-main"), clock=clock
        )

        executor = MagicMock()
        executor.execute = AsyncMock(
            return_value=MagicMock(
                output="tool-ok",
                is_error=False,
                error_code=None,
                error_message=None,
                retryable=False,
                logs=[],
            )
        )
        executor.parallel_safe = MagicMock(return_value=False)
        executor.batch_scope = MagicMock(
            return_value=MagicMock(
                __enter__=lambda s: None, __exit__=lambda s, *a: None
            )
        )
        executor.timeout_for = MagicMock(return_value=10.0)

        loop = AgentLoop(
            provider=p_ds,
            context_builder=s_ds.context_builder,
            tool_executor=executor,
            config=AgentLoopConfig(retry_attempts=3, retry_backoff_seconds=10.0),
        )
        chain = router.resolve_failover_chain(s_ds, "deepseek-flash")
        result = await loop.run(
            user_message="hello",
            system_prompt="sys",
            tools=[ToolDefinition(name="echo", description="echo", parameters={})],
            provider=p_ds,
            context_builder=s_ds.context_builder,
            provider_id="deepseek-main",
            failover_candidates=chain,
            model_router=router,
        )
        assert result.final_response == "done via zai"
        assert len(p_ds.calls) == 1
        # Both step 0 failover and step 1 sticky turn went to zai
        assert len(p_zai.calls) == 2
        assert router.is_cooling_down("deepseek-main", "deepseek-flash")

    @pytest.mark.asyncio
    async def test_loop_skips_non_vision_backup_and_strips_reasoning_signature(
        self,
    ) -> None:
        p_ds = _ScriptedProvider(
            "deepseek-main",
            "deepseek-flash",
            [ProviderBadResponseError("balance", status_code=402)],
        )
        p_pro = _ScriptedProvider("deepseek-main", "deepseek-v4-pro")
        p_zai = _ScriptedProvider(
            "zai", "glm-5.3-flash", [ProviderResponse(content="saw image")]
        )
        s_ds = _slot(
            "deepseek-main",
            ["deepseek-flash", "deepseek-v4-pro"],
            provider=p_ds,
            tags={"deepseek-flash": ["primary"], "deepseek-v4-pro": ["primary"]},
            caps={"deepseek-flash": ModelCapabilities(image_input=True)},
        )
        s_pro = _slot(
            "text-only",
            ["no-vision"],
            provider=p_pro,
            tags={"no-vision": ["primary"]},
            caps={"no-vision": ModelCapabilities(image_input=False)},
        )
        s_zai = _slot(
            "zai",
            ["glm-5.3-flash"],
            provider=p_zai,
            tags={"glm-5.3-flash": ["primary"]},
            caps={"glm-5.3-flash": ModelCapabilities(image_input=True)},
        )
        router = ModelRouter(
            ProviderManager([s_ds, s_pro, s_zai], default_id="deepseek-main")
        )
        loop = AgentLoop(
            provider=p_ds,
            context_builder=s_ds.context_builder,
            config=AgentLoopConfig(retry_attempts=3, retry_backoff_seconds=0.01),
        )
        history = [
            ContextMessage(
                role="assistant",
                content="prev",
                source="assistant",
                reasoning="thought",
                reasoning_signature="sig-from-provider-a",
                has_redacted_thinking=True,
            )
        ]
        result = await loop.run(
            user_message="describe",
            system_prompt="sys",
            user_parts=[
                ContextPart(type="text", text="describe"),
                ContextPart(type="image_base64", data="AA==", mime_type="image/png"),
            ],
            history_messages=history,
            provider=p_ds,
            context_builder=s_ds.context_builder,
            provider_id="deepseek-main",
            failover_candidates=router.resolve_failover_chain(s_ds, "deepseek-flash"),
            model_router=router,
        )
        assert result.final_response == "saw image"
        # Non-vision backup was skipped
        assert len(p_pro.calls) == 0
        assert len(p_zai.calls) == 1
        # Reasoning signature was stripped before calling zai
        sent_messages: list[ContextMessage] = p_zai.calls[0]["messages"]
        assert all(m.reasoning_signature is None for m in sent_messages)
        assert all(not m.has_redacted_thinking for m in sent_messages)


class TestTaskAndPluginFailover:
    @pytest.mark.asyncio
    async def test_motion_planner_and_risk_reviewer_failover_on_429(self) -> None:
        p_zai = _ScriptedProvider(
            "zai",
            "glm-5.3-flash",
            [ProviderRateLimitError("429"), ProviderRateLimitError("429")],
        )
        p_mm = _ScriptedProvider(
            "minimax",
            "MiniMax-M3.1-Flash",
            [
                ProviderResponse(
                    content='{"mood":"happy","gesture":"nod","intensity":0.5,"segments":[]}'
                ),
                ProviderResponse(
                    content='{"verdict":"allow","reason":"safe","evidence":""}'
                ),
            ],
        )
        router = ModelRouter(
            ProviderManager(
                [
                    _slot(
                        "zai",
                        ["glm-5.3-flash"],
                        provider=p_zai,
                        tags={"glm-5.3-flash": ["cheap"]},
                    ),
                    _slot(
                        "minimax",
                        ["MiniMax-M3.1-Flash"],
                        provider=p_mm,
                        tags={"MiniMax-M3.1-Flash": ["cheap"]},
                    ),
                ]
            )
        )

        planner = LLMMotionPlanner(router, model_tag="cheap")
        plan = await planner.plan("你好呀")
        assert plan is not None
        assert len(p_mm.calls) == 1
        assert router.is_cooling_down("zai", "glm-5.3-flash")

        # Next call (risk reviewer) skips cooling zai directly and hits minimax
        reviewer = ModelRiskReviewer(router, RiskReviewConfig(model="cheap"))
        verdict = await reviewer.review(
            RiskReviewRequest(
                tool_name="web_fetch", arguments={"url": "https://example.com"}
            )
        )
        assert verdict.verdict == "allow"
        assert len(p_zai.calls) == 1
        assert len(p_mm.calls) == 2

    @pytest.mark.asyncio
    async def test_failover_chat_provider_used_by_dreaming(self) -> None:
        p_zai = _ScriptedProvider(
            "zai", "glm-5.3-flash", [ProviderRateLimitError("429")]
        )
        p_mm = _ScriptedProvider(
            "minimax",
            "MiniMax-M3.1-Flash",
            [ProviderResponse(content='{"additions":[],"archives":[]}')],
        )
        router = ModelRouter(
            ProviderManager(
                [
                    _slot(
                        "zai",
                        ["glm-5.3-flash"],
                        provider=p_zai,
                        tags={"glm-5.3-flash": ["memory"]},
                    ),
                    _slot(
                        "minimax",
                        ["MiniMax-M3.1-Flash"],
                        provider=p_mm,
                        tags={"MiniMax-M3.1-Flash": ["memory"]},
                    ),
                ]
            )
        )
        candidates = router.resolve_candidates_for_task(
            "memory_dreaming", default_spec="memory", fallback="session"
        )
        proxy = router.failover_provider(candidates, task="memory_dreaming")
        resp = await proxy.chat(
            messages=[], tools=[], model=candidates[0].effective_model
        )
        assert resp.content == '{"additions":[],"archives":[]}'
        assert proxy.last_used is not None and proxy.last_used.slot.id == "minimax"

    @pytest.mark.asyncio
    async def test_m5_models_port_fails_over_and_enforces_model_pin(self) -> None:
        from nahida_bot.plugins.m5_ports import _models

        p_zai = _ScriptedProvider(
            "zai", "glm-5.3-flash", [ProviderRateLimitError("429")]
        )
        p_mm = _ScriptedProvider(
            "minimax", "MiniMax-M3.1-Flash", [ProviderResponse(content="screen ok")]
        )
        router = ModelRouter(
            ProviderManager(
                [
                    _slot(
                        "zai",
                        ["glm-5.3-flash"],
                        provider=p_zai,
                        tags={"glm-5.3-flash": ["vision"]},
                    ),
                    _slot(
                        "minimax",
                        ["MiniMax-M3.1-Flash"],
                        provider=p_mm,
                        tags={"MiniMax-M3.1-Flash": ["vision"]},
                    ),
                ]
            )
        )
        bridge = MagicMock()
        bridge._plugin_id = "builtin-desktop"
        bridge.get_model_router.return_value = router

        port = _models(bridge, lambda: None, lambda: None)
        routed = port.resolve_for_task(
            "desktop_screen_observe", default_spec="vision", fallback="disabled"
        )
        assert routed is not None
        resp = await routed.slot.provider.chat(messages=[], model=routed.model)
        assert resp.content == "screen ok"
        assert len(p_zai.calls) == 1 and len(p_mm.calls) == 1

        # Changing requested model outside host routing still fails closed
        with pytest.raises(PermissionError):
            await routed.slot.provider.chat(messages=[], model="other-model")

    @pytest.mark.asyncio
    async def test_api_bridge_llm_chat_fails_over_and_reports_actual_model(
        self,
    ) -> None:
        from nahida_bot.plugins.api_bridge import RealBotAPI

        p_zai = _ScriptedProvider(
            "zai", "glm-5.3-flash", [ProviderRateLimitError("429")]
        )
        p_mm = _ScriptedProvider(
            "minimax",
            "MiniMax-M3.1-Flash",
            [ProviderResponse(content="joiner-decision")],
        )
        pm = ProviderManager(
            [
                _slot(
                    "zai",
                    ["glm-5.3-flash"],
                    provider=p_zai,
                    tags={"glm-5.3-flash": ["cheap"]},
                ),
                _slot(
                    "minimax",
                    ["MiniMax-M3.1-Flash"],
                    provider=p_mm,
                    tags={"MiniMax-M3.1-Flash": ["cheap"]},
                ),
            ]
        )
        router = ModelRouter(pm)
        perms = MagicMock()
        bridge = RealBotAPI(
            plugin_id="conversation_joiner",
            manifest=MagicMock(),
            event_bus=MagicMock(),
            workspace_manager=None,
            memory_store=None,
            permission_checker=perms,
            tool_registry=MagicMock(),
            handler_registry=MagicMock(),
            command_registry=MagicMock(),
            provider_manager=pm,
            model_router=router,
        )
        resp = await bridge.llm_chat(
            [{"role": "user", "content": "should I join?"}],
            model="cheap",
        )
        assert resp.content == "joiner-decision"
        assert resp.provider == "minimax"
        assert resp.model == "MiniMax-M3.1-Flash"
        assert router.is_cooling_down("zai", "glm-5.3-flash")

    @pytest.mark.asyncio
    async def test_session_runner_skips_cooling_default_route_and_image_fallback_fails_over(
        self,
    ) -> None:
        from nahida_bot.core.config import MultimodalConfig
        from nahida_bot.core.session_runner import (
            SessionRunner,
            _SessionRunRequest,
            _SessionRunRuntime,
        )
        from nahida_bot.plugins.base import InboundAttachment

        clock = _FakeClock()
        p_ds = _ScriptedProvider("deepseek-main", "deepseek-flash")
        p_zai = _ScriptedProvider(
            "zai", "glm-5.3-flash", [ProviderRateLimitError("429")]
        )
        p_mm = _ScriptedProvider(
            "minimax", "MiniMax-M3.1-Flash", [ProviderResponse(content="a red square")]
        )
        s_ds = _slot(
            "deepseek-main",
            ["deepseek-flash"],
            provider=p_ds,
            tags={"deepseek-flash": ["primary"]},
            caps={"deepseek-flash": ModelCapabilities(image_input=True)},
        )
        s_zai = _slot(
            "zai",
            ["glm-5.3-flash"],
            provider=p_zai,
            tags={"glm-5.3-flash": ["primary", "vision"]},
            caps={"glm-5.3-flash": ModelCapabilities(image_input=True)},
        )
        s_mm = _slot(
            "minimax",
            ["MiniMax-M3.1-Flash"],
            provider=p_mm,
            tags={"MiniMax-M3.1-Flash": ["primary", "vision"]},
            caps={"MiniMax-M3.1-Flash": ModelCapabilities(image_input=True)},
        )
        pm = ProviderManager([s_ds, s_zai, s_mm], default_id="deepseek-main")
        router = ModelRouter(pm, clock=clock)
        runner = SessionRunner(
            provider_manager=pm,
            model_router=router,
            multimodal_config=MultimodalConfig(image_fallback_model=""),
        )

        # Put default route deepseek-flash into cooldown; default session skips directly to healthy zai
        router.record_failure(
            "deepseek-main", "deepseek-flash", ProviderRateLimitError("429")
        )
        req = _SessionRunRequest(
            user_message="hi",
            session_id="sess-1",
            system_prompt="sys",
            workspace_id=None,
            workspace_root=None,
            attachments=(),
            message_context=None,
            provider_id=None,
            model=None,
            reasoning_effort=None,
            tool_allowlist=None,
            tool_filter=None,
            source_tag="user_input",
            agent_instruction="",
            trigger_kind="mention",
            ephemeral_context="",
            attention_episode_id="",
            stop_event=None,
        )
        runtime = _SessionRunRuntime(request=req)
        await runner._resolve_session_route(runtime)
        assert runtime.provider_slot.id == "zai"
        assert runtime.effective_model == "glm-5.3-flash"
        assert len(runtime.failover_candidates) == 3

        # Image fallback fails over from 429'd zai to minimax
        att = InboundAttachment(
            kind="image",
            platform_id="img-1",
            url="https://example.com/a.png",
            mime_type="image/png",
        )
        desc = await runner._auto_describe_image(att)
        assert desc == "a red square"
        assert len(p_zai.calls) == 1
        assert len(p_mm.calls) == 1


def test_repo_config_yaml_tag_failover_chains() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    settings = load_settings(config_yaml=str(repo_root / "config.yaml"))
    from nahida_bot.core.app import (
        _model_capabilities_from_config,
        _provider_model_entries,
    )

    slots = []
    for pid, cfg in settings.providers.items():
        entries = _provider_model_entries(cfg.models)
        slots.append(
            ProviderSlot(
                id=pid,
                provider=None,  # type: ignore[arg-type]
                context_builder=None,  # type: ignore[arg-type]
                default_model=entries[0][0],
                available_models=[n for n, _, _ in entries],
                capabilities_by_model={
                    n: _model_capabilities_from_config(r) for n, r, _ in entries
                },
                tags_by_model={n: t for n, _, t in entries if t},
            )
        )
    router = ModelRouter(
        ProviderManager(slots, default_id=settings.default_provider or "")
    )
    assert [
        (c.slot.id, c.effective_model) for c in router.resolve_candidates("primary")
    ] == [
        ("deepseek-main", "deepseek-flash"),
        ("deepseek-main", "deepseek-v4-pro"),
        ("zai", "glm-5.3-flash"),
        ("zai", "glm-5.2"),
        ("minimax", "MiniMax-M3.1-Flash"),
    ]
    assert [
        (c.slot.id, c.effective_model) for c in router.resolve_candidates("cheap")
    ] == [
        ("zai", "glm-5.3-flash"),
        ("minimax", "MiniMax-M3.1-Flash"),
    ]
    assert [
        (c.slot.id, c.effective_model) for c in router.resolve_candidates("memory")
    ] == [
        ("zai", "glm-5.3-flash"),
        ("minimax", "MiniMax-M3.1-Flash"),
    ]
    assert [
        (c.slot.id, c.effective_model) for c in router.resolve_candidates("vision")
    ] == [
        ("zai", "glm-5.3-flash"),
        ("minimax", "MiniMax-M3.1-Flash"),
        ("siliconflow", "Qwen/Qwen3.6-35B-A3B"),
    ]
    assert [
        (c.slot.id, c.effective_model) for c in router.resolve_candidates("embedding")
    ] == [
        ("siliconflow", "Qwen/Qwen3-Embedding-8B"),
    ]
