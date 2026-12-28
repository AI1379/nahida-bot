"""Conversation joiner plugin."""

from __future__ import annotations

import asyncio
from nahida_bot_sdk.runtime import background_task
import json
import random
import re
import time
from collections.abc import Callable, Iterable
from collections import deque
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from nahida_bot.core.chat_address import ChatAddress, address_from_inbound
from nahida_bot.core.events import (
    MessageObserved,
    MessagePayload,
    MessageReceived,
    MessageSent,
    PokeEvent,
    PokePayload,
)
from nahida_bot.core.message_context import (
    MESSAGE_CONTEXT_INSTRUCTION,
    context_from_inbound,
    render_message_with_context,
)
from nahida_bot.plugins.base import (
    AttentionFrame,
    ChatContext,
    InboundMessage,
    MessageContext,
    Plugin,
    SenderContext,
)
from nahida_bot.plugins.conversation_joiner.config import (
    EffectiveJoinerConfig,
    EngagementConfig,
    effective_group_config,
    parse_conversation_joiner_config,
)
from nahida_bot.plugins.conversation_joiner.state import (
    EngagementStateMachine,
    PresenceSnapshot,
)
from nahida_bot.plugins.conversation_joiner.social import SocialContinuity, SocialTurn
from nahida_bot.plugins.conversation_joiner.social_prompts import SOCIAL_CONTEXT_RULES
from nahida_bot_sdk.messaging import AgentContextRequest


@dataclass(slots=True, frozen=True)
class _SecretaryDecision:
    should_join: bool
    confidence: float
    reason: str
    entry_style: str = ""
    focus: str = ""
    reply_mode: str = ""
    reply_anchor_message_id: str = ""


@dataclass(slots=True, frozen=True)
class _PersonaContextCache:
    text: str
    loaded_at: float


@dataclass(slots=True, frozen=True)
class _PendingRequest:
    requested_at: float
    session_id: str
    anchor_id: str
    batch: tuple[InboundMessage, ...] = ()
    batch_started: float = 0
    episode_id: str = ""


@dataclass(slots=True, frozen=True)
class _BatchFlushContext:
    """Stable dependencies and state for one engagement-batch flush."""

    chat_key: str
    address: ChatAddress
    config: EffectiveJoinerConfig
    engagement: EngagementConfig
    session_id: str
    state_machine: EngagementStateMachine
    batch: Any
    now: float


@dataclass(slots=True, frozen=True)
class _EngagementMessageContext:
    """Stable inputs for one engaged/cooling observed message."""

    address: ChatAddress
    config: EffectiveJoinerConfig
    engagement: EngagementConfig
    session_id: str
    state_machine: EngagementStateMachine
    chat_key: str
    now: float
    message: InboundMessage


@dataclass(slots=True, frozen=True)
class _BatchDispatch:
    """A continue-gate-approved agent request."""

    anchor: InboundMessage
    reply_to_message_id: str | None
    instruction: str
    decision: _SecretaryDecision | None


@dataclass(slots=True, frozen=True)
class _GateOutcome:
    """Parsed continue-gate result or a retryable failure reason."""

    decision: _SecretaryDecision | None
    failure_reason: str = ""


class ConversationJoinerPlugin(Plugin):
    """Observe group chat and request the main agent when joining makes sense."""

    def __init__(self, api: Any, manifest: Any) -> None:
        super().__init__(api, manifest)
        self._config = parse_conversation_joiner_config(self.manifest.config)
        self._contexts: dict[str, deque[InboundMessage]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._last_decision_at: dict[str, float] = {}
        self._last_triggered_at: dict[str, float] = {}
        self._triggered_at: dict[str, list[float]] = {}
        self._persona_context_cache: _PersonaContextCache | None = None
        self._persona_context_lock = asyncio.Lock()
        self._sample_random = random.random
        self._sm: EngagementStateMachine | None = None
        self._pending_requests: dict[str, _PendingRequest] = {}
        self._monitor_tasks: dict[str, asyncio.Task[None]] = {}
        self._last_direct_engaged_message_id: dict[str, str] = {}
        self._social = (
            SocialContinuity(api, self._config.inner_thoughts)
            if self._config.inner_thoughts.enabled
            else None
        )

    async def on_load(self) -> None:
        self.api.subscribe(MessageObserved, self._on_message_observed)
        self.api.subscribe(MessageReceived, self._on_message_received)
        if self._config.prefilter.enable_poke:
            self.api.subscribe(PokeEvent, self._on_poke)
        if self._has_any_engagement_enabled():
            self._sm = EngagementStateMachine(self.api.logger)
        if self._has_any_engagement_enabled() or self._social is not None:
            self.api.subscribe(MessageSent, self._on_message_sent)
        if self._social is not None:
            self.api.register_prompt_supplement(
                "social_continuity_rules", SOCIAL_CONTEXT_RULES
            )
            self.api.register_context_provider(
                "social_continuity", self._social_context
            )
            self.api.register_status_provider(
                "social_continuity", self._social_status, label="Social Continuity"
            )
        self.api.register_status_provider(
            "engagement",
            self._status_provider,
            label="Conversation Engagement",
        )
        self.api.logger.info(
            "conversation_joiner.loaded",
            engagement=self._config.engagement.enabled,
            group_count=len(self._config.groups),
        )

    def _has_any_engagement_enabled(self) -> bool:
        if self._config.engagement.enabled:
            return True
        return any(
            group.engagement is not None and group.engagement.enabled
            for group in self._config.groups.values()
        )

    async def on_unload(self) -> None:
        if self._social is not None:
            self._social.deactivate()
        if self._sm is not None:
            self._sm.cancel_all_timers()
        await self._cancel_tasks()

    async def on_disable(self) -> None:
        if self._social is not None:
            self._social.deactivate()
        if self._sm is not None:
            self._sm.cancel_all_timers()
        await self._cancel_tasks()

    async def on_enable(self) -> None:
        if self._social is not None:
            self._social.active = True

    async def _social_context(self, request: AgentContextRequest) -> str | None:
        social = self._social
        if social is None or not social.accepts(request):
            return None
        ctx = request.message_context
        address = ChatAddress.from_inbound(
            ctx.channel, ctx.chat_id, chat_type=ctx.chat_type
        )
        cfg = effective_group_config(self._config, address.chat_key)
        persona = await self._load_persona_context(cfg)
        return await social.prepare_context(
            request, cfg, persona, list(self._contexts.get(address.chat_key, ()))
        )

    async def _social_status(self, *, session_id: str, chat_key: str) -> str | None:
        if self._social is None or not self._social.active:
            return None
        cfg = effective_group_config(self._config, chat_key)
        persona = await self._load_persona_context(cfg)
        return (
            await self._social.status(chat_key, session_id, persona)
            or "No active social state."
        )

    def _social_turn(
        self,
        chat_key: str,
        persona: str,
        messages: list[InboundMessage],
        trigger_id: str,
    ) -> SocialTurn:
        session_id = self._resolve_active_session_id(
            ChatAddress.parse(chat_key), fallback=chat_key
        )
        return SocialTurn(chat_key, session_id, persona, tuple(messages), trigger_id)

    async def _gate_chat(
        self, system: str, prompt: str, turn: SocialTurn, *, model: str, max_tokens: int
    ) -> str:
        work = self._run_status(turn.session_id).get("group_work", [])
        visible = {m.message_id for m in turn.messages}
        work = [w for w in work if w["message_id"] in visible]
        if work:
            prompt += (
                "\nPublic requests in progress (IDs and phases only): "
                + json.dumps(work, ensure_ascii=False)
                + "\nWhile waiting for tools, consider if a clear follow-up or an "
                "answer to your question needs attention now. You may request a "
                "decision without requiring a spoken reply. Check addressees and "
                "intervening topics. Silence leaves the conversation available later."
            )
        if self._social is not None:
            return await self._social.chat(
                turn, system=system, prompt=prompt, model=model
            )
        response = await self.api.llm_chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            model=model,
            temperature=0.0,
            max_tokens=max_tokens,
            tools=[],
        )
        return str(getattr(response, "content", "") or "")

    async def _cancel_tasks(self) -> None:
        if not self._tasks:
            return
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._monitor_tasks.clear()

    async def _on_message_observed(self, event: MessageObserved) -> None:
        message: InboundMessage = event.payload.message
        address = _address_from_message(message)
        if address is None:
            return
        cfg = effective_group_config(self._config, address.chat_key)
        if not cfg.enabled:
            return

        task = background_task(self.api, self._handle_observed(event, address, cfg))
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)

    async def _on_message_received(self, event: MessageReceived) -> None:
        """Observe a group message that already has a reactive agent path.

        Channels historically emit either MessageObserved or MessageReceived.
        Subscribing to both makes attention orthogonal to response: direct
        mentions and ``always``-mode messages update the same short-term
        context without asking ConversationJoiner to trigger a duplicate run.
        """
        message: InboundMessage = event.payload.message
        address = _address_from_message(message)
        if address is None:
            return
        cfg = effective_group_config(self._config, address.chat_key)
        if not cfg.enabled:
            return
        task = background_task(
            self.api, self._remember_triggered_observation(message, address, cfg)
        )
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)

    async def _remember_triggered_observation(
        self,
        message: InboundMessage,
        address: ChatAddress,
        cfg: EffectiveJoinerConfig,
    ) -> None:
        chat_key = address.chat_key
        lock = self._locks.setdefault(chat_key, asyncio.Lock())
        async with lock:
            self._remember_context(chat_key, message, cfg)
            sm = self._sm
            if sm is None or not cfg.engagement.enabled:
                return
            now = time.monotonic()
            sm.decay_engagement_score(chat_key, now, cfg.engagement)
            sm.record_observation(
                chat_key,
                now,
                max_age_seconds=_observation_retention_seconds(cfg.engagement),
            )

    async def _on_poke(self, event: PokeEvent) -> None:
        """Receive a PokeEvent, synthesize a tagged InboundMessage, and route it
        through the same handling path as an observed message.

        Poke is a weak group-interaction signal: it is treated as an ordinary
        ambient message carrying a ``poke`` marker (in ``extra_tags`` and
        ``raw_event``), so it flows through the existing gate, batching and
        cooldown unchanged — no immediate flush, no cooldown break.
        """
        payload = event.payload
        # Friend-scene pokes are out of scope: the state machine and
        # request_agent_response are group-only.
        if payload.scene != "group":
            return
        address = payload.chat_address
        if address.target_type != "group" or not address.is_typed:
            return
        cfg = effective_group_config(self._config, address.chat_key)
        if not cfg.enabled or not cfg.prefilter.enable_poke:
            return

        message = _synthesize_poke_message(payload, cfg.prefilter.poke_text_template)
        synthetic_event = MessageObserved(
            payload=MessagePayload(
                message=message,
                session_id=payload.session_id or address.chat_key,
            ),
            source="poke",
        )
        task = background_task(
            self.api, self._handle_observed(synthetic_event, address, cfg)
        )
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.api.logger.warning(
                "conversation_joiner.task_failed",
                error=f"{type(exc).__name__}: {exc}",
            )

    async def _handle_observed(
        self,
        event: MessageObserved,
        address: ChatAddress,
        cfg: EffectiveJoinerConfig,
    ) -> None:
        chat_key = address.chat_key
        lock = self._locks.setdefault(chat_key, asyncio.Lock())
        async with lock:
            message: InboundMessage = event.payload.message
            session_id = self._resolve_active_session_id(
                address,
                fallback=event.payload.session_id or chat_key,
            )
            now = time.monotonic()

            self._remember_context(chat_key, message, cfg)

            text = message.text.strip()
            keyword_hit = _has_keyword_hint(text, cfg.prefilter.keyword_hints)
            poke_hit = _is_poke_message(message)

            # --- Engagement state machine path ---
            sm = self._sm
            if sm is not None and cfg.engagement.enabled:
                await self._handle_with_state_machine(
                    event,
                    address,
                    cfg,
                    sm,
                    chat_key,
                    session_id,
                    now,
                    message,
                    keyword_hit,
                    poke_hit,
                )
                return

            # --- Original single-trigger path (engagement disabled) ---
            skip_reason = self._prefilter_skip_reason(
                message,
                cfg,
                keyword_hit=keyword_hit,
                poke_hit=poke_hit,
            )
            if skip_reason:
                self.api.logger.debug(
                    "conversation_joiner.prefilter_skipped",
                    reason=skip_reason,
                    chat_key=chat_key,
                    message_id=message.message_id,
                )
                return

            # --- Original single-trigger path (engagement disabled) ---
            if self._join_blocked(session_id):
                self.api.logger.debug(
                    "conversation_joiner.prefilter_skipped",
                    reason="active_run",
                    chat_key=chat_key,
                    session_id=session_id,
                )
                return
            if self._is_debounced(chat_key, cfg, now):
                return
            if self._is_in_cooldown(chat_key, cfg, now):
                return
            if not self._has_hourly_budget(chat_key, cfg, now):
                return
            sample_rate = _select_sample_rate(
                cfg,
                keyword_hit=keyword_hit,
                poke_hit=poke_hit,
            )
            sample_passed, sample_roll = _sample_gate_passes(
                sample_rate,
                self._sample_random,
            )
            if not sample_passed:
                self.api.logger.debug(
                    "conversation_joiner.sample_skipped",
                    chat_key=chat_key,
                    message_id=message.message_id,
                    sample_rate=sample_rate,
                    sample_roll=round(sample_roll, 6),
                    keyword_hit=keyword_hit,
                    poke_hit=poke_hit,
                )
                return

            self._last_decision_at[chat_key] = now
            decision = await self._ask_secretary(message, chat_key, cfg)
            if decision is None:
                return
            if not decision.should_join:
                self.api.logger.debug(
                    "conversation_joiner.decision_skipped",
                    reason="should_join_false",
                    chat_key=chat_key,
                    confidence=decision.confidence,
                )
                return
            if decision.confidence < cfg.threshold or not decision.reason:
                self.api.logger.debug(
                    "conversation_joiner.decision_skipped",
                    reason="below_threshold_or_empty_reason",
                    chat_key=chat_key,
                    confidence=decision.confidence,
                    threshold=cfg.threshold,
                )
                return
            if self._join_blocked(session_id):
                return
            if self._is_in_cooldown(chat_key, cfg, time.monotonic()):
                return
            if not self._has_hourly_budget(chat_key, cfg, time.monotonic()):
                return

            instruction = _build_agent_instruction(decision)
            await self.api.request_agent_response(
                message,
                session_id=session_id,
                reason=decision.reason,
                instruction=instruction,
                attention_frame=self._build_attention_frame(
                    message,
                    chat_key=chat_key,
                    cfg=cfg,
                    decision=decision,
                ),
            )
            triggered_now = time.monotonic()
            self._last_triggered_at[chat_key] = triggered_now
            self._triggered_at.setdefault(chat_key, []).append(triggered_now)
            self.api.logger.info(
                "conversation_joiner.agent_requested",
                chat_key=chat_key,
                session_id=session_id,
                confidence=decision.confidence,
                reason=decision.reason[:200],
            )

    async def _handle_with_state_machine(
        self,
        event: MessageObserved,
        address: ChatAddress,
        cfg: EffectiveJoinerConfig,
        sm: EngagementStateMachine,
        chat_key: str,
        session_id: str,
        now: float,
        message: InboundMessage,
        keyword_hit: bool,
        poke_hit: bool,
    ) -> None:
        """Handle an observed message through the engagement state machine."""
        engagement_cfg = cfg.engagement
        state = sm.get_state(chat_key)
        sm.decay_engagement_score(chat_key, now, engagement_cfg)

        # Check exit conditions BEFORE updating observation timestamp,
        # so idle detection uses the previous observation gap.
        if state.state in ("engaged", "cooling"):
            exit_reason = sm.check_exit_conditions(chat_key, now, engagement_cfg)
            if exit_reason:
                self.api.logger.info(
                    "conversation_joiner.engagement_exit",
                    chat_key=chat_key,
                    reason=exit_reason,
                    prev_state=state.state,
                )
                sm.transition_to_observing(chat_key, now, reason=exit_reason)
                state = sm.get_state(chat_key)

        sm.record_observation(
            chat_key,
            now,
            max_age_seconds=_observation_retention_seconds(engagement_cfg),
        )

        current_state = state.state

        if current_state == "observing":
            # Prefilter only gates the join gate, not observation bookkeeping.
            skip_reason = self._prefilter_skip_reason(
                message,
                cfg,
                keyword_hit=keyword_hit,
                poke_hit=poke_hit,
            )
            if skip_reason:
                self.api.logger.debug(
                    "conversation_joiner.prefilter_skipped",
                    reason=skip_reason,
                    chat_key=chat_key,
                    message_id=message.message_id,
                )
                return
            await self._handle_observing_state(
                event,
                address,
                cfg,
                sm,
                engagement_cfg,
                chat_key,
                session_id,
                now,
                message,
                keyword_hit,
                poke_hit,
            )

        elif current_state == "joining":
            # An unrelated long-running tool does not keep a silent join alive.
            if not self._proactive_active(session_id):
                sm.transition_to_observing(
                    chat_key,
                    now,
                    reason="stale_joining",
                )

        elif current_state in ("engaged", "cooling"):
            message_context = _EngagementMessageContext(
                address=address,
                config=cfg,
                engagement=engagement_cfg,
                session_id=session_id,
                state_machine=sm,
                chat_key=chat_key,
                now=now,
                message=message,
            )
            if current_state == "engaged":
                await self._handle_engaged_message(message_context)
            else:
                self._handle_cooling_message(message_context)

    async def _handle_engaged_message(
        self,
        context: _EngagementMessageContext,
    ) -> None:
        """Buffer one engaged message and flush only after a quiet period."""
        state_machine = context.state_machine
        batch_full = state_machine.append_to_batch(
            context.chat_key,
            context.message,
            context.engagement,
            context.now,
        )
        if (
            context.engagement.batching.flush_on_mention
            and context.message.mentions_bot
        ):
            await self._flush_batch_from_message(context)
            return
        if batch_full:
            self.api.logger.debug(
                "conversation_joiner.batch_full",
                chat_key=context.chat_key,
            )
            await self._flush_batch_from_message(context)
            return

        # Every new message moves the timer forward so the bot does not cut
        # into a burst merely because the first-message timer expired.
        self._schedule_message_context_flush(
            context,
            context.engagement.batching.window_seconds,
        )

    def _handle_cooling_message(
        self,
        context: _EngagementMessageContext,
    ) -> None:
        """Buffer during cooldown and arm a flush without needing a later message."""
        state_machine = context.state_machine
        state_machine.append_to_batch(
            context.chat_key,
            context.message,
            context.engagement,
            context.now,
        )
        transitioned = state_machine.try_transition_from_cooling(
            context.chat_key,
            context.now,
            context.engagement.response_cooldown_seconds,
        )
        if transitioned:
            self.api.logger.debug(
                "conversation_joiner.cooling_to_engaged",
                chat_key=context.chat_key,
            )
        state = state_machine.get_state(context.chat_key)
        cooldown_remaining = (
            0.0
            if transitioned
            else max(
                0.0,
                context.engagement.response_cooldown_seconds
                - (context.now - state.state_updated_at),
            )
        )
        self._schedule_message_context_flush(
            context,
            max(context.engagement.batching.window_seconds, cooldown_remaining),
        )

    def _schedule_message_context_flush(
        self,
        context: _EngagementMessageContext,
        delay_seconds: float,
    ) -> None:
        context.state_machine.schedule_window_flush(
            context.chat_key,
            delay_seconds,
            lambda ck=context.chat_key: self._start_window_flush_task(
                ck,
                context.address,
                context.config,
                context.engagement,
                context.session_id,
            ),
        )

    async def _flush_batch_from_message(
        self,
        context: _EngagementMessageContext,
    ) -> None:
        await self._flush_batch(
            context.chat_key,
            context.address,
            context.config,
            context.engagement,
            context.session_id,
        )

    async def _flush_batch(
        self,
        chat_key: str,
        address: ChatAddress,
        cfg: EffectiveJoinerConfig,
        engagement_cfg: EngagementConfig,
        session_id: str,
    ) -> None:
        """Flush the current engagement batch through continue_gate and optionally
        request the agent."""
        sm = self._sm
        if sm is None:
            return
        batch = sm.get_batch(chat_key)
        if batch is None or not batch.messages:
            sm.clear_batch(chat_key)
            return
        if self._remove_handled(batch, session_id) and not batch.messages:
            sm.clear_batch(chat_key)
            return
        context = _BatchFlushContext(
            chat_key=chat_key,
            address=address,
            config=cfg,
            engagement=engagement_cfg,
            session_id=session_id,
            state_machine=sm,
            batch=batch,
            now=time.monotonic(),
        )
        if self._guard_batch_flush(context):
            return
        dispatch = await self._evaluate_batch_continue_gate(context)
        if dispatch is None:
            return
        # The original work may have resumed during the gate call. Keep the
        # other speakers' messages for a fresh decision if the batch changed.
        if self._remove_handled(batch, session_id) or self._join_blocked(session_id):
            if batch.messages:
                self._reschedule_batch_context(
                    context, cfg.decision_timeout_seconds, reason="context_changed"
                )
            else:
                sm.clear_batch(chat_key)
            return
        await self._request_batch_agent(context, dispatch)

    def _remove_handled(self, batch: Any, session_id: str) -> bool:
        handled = self._run_status(session_id).get("handled_message_ids", ())
        keep = [m for m in batch.messages if m.message_id not in handled]
        if len(keep) == len(batch.messages):
            return False
        batch.messages[:] = keep
        batch.total_chars = sum(len(m.text) for m in keep)
        return True

    def _guard_batch_flush(self, context: _BatchFlushContext) -> bool:
        """Defer or discard a batch that is not currently eligible to flush."""
        state_machine = context.state_machine
        state_machine.decay_engagement_score(
            context.chat_key,
            context.now,
            context.engagement,
        )
        exit_reason = state_machine.check_exit_conditions(
            context.chat_key,
            context.now,
            context.engagement,
        )
        if exit_reason:
            self._exit_engagement(context, exit_reason)
            return True

        batch_age = max(0.0, context.now - context.batch.started_at)
        if batch_age >= context.engagement.batching.max_batch_age_seconds:
            self._drop_batch(
                context,
                reason="stale_batch",
                batch_age_seconds=batch_age,
            )
            return True

        if context.chat_key in self._pending_requests or self._join_blocked(
            context.session_id
        ):
            self._reschedule_batch_context(
                context,
                context.config.decision_timeout_seconds,
                reason="active_run",
            )
            return True

        state = state_machine.get_state(context.chat_key)
        cooldown = context.engagement.response_cooldown_seconds
        elapsed = context.now - state.state_updated_at
        if state.state == "cooling" and elapsed < cooldown:
            self._reschedule_batch_context(
                context,
                cooldown - elapsed,
                reason="cooling",
            )
            return True

        if self._has_hourly_budget(
            context.chat_key,
            context.config,
            context.now,
        ):
            return False
        self.api.logger.debug(
            "conversation_joiner.batch_budget_exhausted",
            chat_key=context.chat_key,
            batch_size=len(context.batch.messages),
        )
        state_machine.clear_batch(context.chat_key)
        return True

    async def _evaluate_batch_continue_gate(
        self,
        context: _BatchFlushContext,
    ) -> _BatchDispatch | None:
        """Evaluate continue-gate policy and return a dispatch when approved."""
        continue_config = context.engagement.continue_gate
        if not continue_config.enabled:
            return _BatchDispatch(
                anchor=context.batch.messages[-1],
                reply_to_message_id=None,
                instruction=_build_engaged_batch_instruction(context.batch),
                decision=None,
            )
        if len(context.batch.messages) < continue_config.min_messages:
            self._reschedule_batch_context(
                context,
                continue_config.evaluate_interval_seconds,
                reason="insufficient_messages",
            )
            return None

        presence = context.state_machine.presence_snapshot(
            context.chat_key,
            context.now,
            context.engagement.presence.window_seconds,
        )
        outcome = await self._ask_continue_gate(
            context.batch,
            context.chat_key,
            context.config,
            context.engagement,
            presence,
        )
        decision = outcome.decision
        if decision is None:
            self._retry_batch_after_failure(
                context,
                reason=outcome.failure_reason or "gate_unavailable",
            )
            return None
        reply_mode = decision.reply_mode.strip().lower()
        direct_signal = any(message.mentions_bot for message in context.batch.messages)
        effective_threshold = _effective_continue_threshold(
            continue_config.threshold,
            context.engagement,
            presence,
            has_direct_signal=direct_signal,
        )
        rejected = (
            not decision.should_join
            or decision.confidence < effective_threshold
            or reply_mode == "no_reply"
        )
        if rejected:
            self._reject_batch_continue_gate(
                context,
                decision,
                reply_mode=reply_mode,
                effective_threshold=effective_threshold,
                presence=presence,
            )
            return None
        anchor, reply_to_message_id = _select_batch_reply_anchor(
            context.batch,
            decision,
        )
        return _BatchDispatch(
            anchor=anchor,
            reply_to_message_id=reply_to_message_id,
            instruction=_build_continue_agent_instruction(decision, context.batch),
            decision=decision,
        )

    def _reject_batch_continue_gate(
        self,
        context: _BatchFlushContext,
        decision: _SecretaryDecision,
        *,
        reply_mode: str,
        effective_threshold: float,
        presence: PresenceSnapshot,
    ) -> None:
        confident_silence = not decision.should_join or reply_mode == "no_reply"
        score_signal = (
            max(0.0, 1.0 - decision.confidence) * 0.25
            if confident_silence
            else decision.confidence * 0.5
        )
        context.state_machine.update_engagement_score(
            context.chat_key,
            score_signal,
            context.engagement.engagement_score_alpha,
            context.now,
        )
        exit_gate = context.engagement.exit_gate
        if exit_gate.enabled and (
            confident_silence or decision.confidence < exit_gate.low_value_threshold
        ):
            context.state_machine.increment_low_value_strike(context.chat_key)
        self.api.logger.debug(
            "conversation_joiner.continue_gate_rejected",
            chat_key=context.chat_key,
            confidence=decision.confidence,
            threshold=context.engagement.continue_gate.threshold,
            effective_threshold=round(effective_threshold, 3),
            reply_mode=reply_mode,
            bot_share=round(presence.bot_share, 3),
            low_value_strikes=context.state_machine.get_state(
                context.chat_key
            ).low_value_strikes,
        )
        context.state_machine.clear_batch(context.chat_key)
        exit_reason = context.state_machine.check_exit_conditions(
            context.chat_key,
            context.now,
            context.engagement,
        )
        if exit_reason:
            self._exit_engagement(context, exit_reason)

    async def _request_batch_agent(
        self,
        context: _BatchFlushContext,
        dispatch: _BatchDispatch,
    ) -> None:
        """Register request state, call the agent API, and clear a sent batch."""
        batch_size = len(context.batch.messages)
        triggered_at = time.monotonic()
        self._last_triggered_at[context.chat_key] = triggered_at
        self._triggered_at.setdefault(context.chat_key, []).append(triggered_at)
        state = context.state_machine.get_state(context.chat_key)
        state.last_triggered_at = triggered_at
        state.triggered_timestamps.append(triggered_at)
        self._pending_requests[context.chat_key] = _PendingRequest(
            requested_at=triggered_at,
            session_id=context.session_id,
            anchor_id=dispatch.anchor.message_id,
            batch=tuple(context.batch.messages),
            batch_started=context.batch.started_at,
            episode_id=state.episode_id,
        )
        monitor_interval = context.config.decision_timeout_seconds * 3
        self._start_monitor(
            context.chat_key,
            context.session_id,
            timeout=monitor_interval,
            interval=monitor_interval,
        )

        try:
            if self._social is not None:
                await self._social.bind_reply_anchor(
                    context.chat_key, context.session_id, dispatch.anchor.message_id
                )
            await self.api.request_agent_response(
                dispatch.anchor,
                session_id=context.session_id,
                reason=f"engaged continue (batch of {batch_size})",
                instruction=dispatch.instruction,
                observed_messages=tuple(context.batch.messages),
                reply_to_message_id=dispatch.reply_to_message_id,
                attention_frame=self._batch_attention_frame(
                    context,
                    dispatch,
                    episode_id=state.episode_id,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            self._clear_pending_request(context.chat_key)
            self._retry_batch_after_failure(
                context,
                reason="agent_request_failed",
            )
            self.api.logger.warning(
                "conversation_joiner.engaged_agent_request_failed",
                chat_key=context.chat_key,
                session_id=context.session_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            return

        context.state_machine.clear_batch(context.chat_key)
        self.api.logger.info(
            "conversation_joiner.engaged_agent_requested",
            chat_key=context.chat_key,
            session_id=context.session_id,
            batch_size=batch_size,
        )

    @staticmethod
    def _batch_attention_frame(
        context: _BatchFlushContext,
        dispatch: _BatchDispatch,
        *,
        episode_id: str,
    ) -> AttentionFrame:
        decision = dispatch.decision
        return AttentionFrame(
            trigger_kind="engaged_continue",
            episode_id=episode_id,
            anchor_message_id=dispatch.anchor.message_id,
            messages=tuple(context.batch.messages),
            reason=decision.reason if decision is not None else "",
            focus=decision.focus if decision is not None else "",
            reply_to_message_id=dispatch.reply_to_message_id,
            max_chars=context.engagement.batching.max_chars,
        )

    def _reschedule_batch_context(
        self,
        context: _BatchFlushContext,
        delay: float,
        *,
        reason: str,
    ) -> None:
        self._reschedule_flush(
            context.chat_key,
            context.address,
            context.config,
            context.engagement,
            context.session_id,
            delay,
            reason=reason,
        )

    def _retry_batch_after_failure(
        self,
        context: _BatchFlushContext,
        *,
        reason: str,
    ) -> None:
        """Back off a retryable batch failure and eventually drop stale work."""
        continue_config = context.engagement.continue_gate
        failures = context.state_machine.record_batch_gate_failure(context.chat_key)
        if failures >= continue_config.max_failures:
            context.state_machine.increment_low_value_strike(context.chat_key)
            context.state_machine.update_engagement_score(
                context.chat_key,
                0.0,
                context.engagement.engagement_score_alpha,
                context.now,
            )
            self._drop_batch(
                context,
                reason=f"{reason}_limit",
                gate_failures=failures,
            )
            return
        delay = min(
            continue_config.evaluate_interval_seconds * (2 ** (failures - 1)),
            continue_config.max_retry_seconds,
        )
        self._reschedule_batch_context(
            context,
            delay,
            reason=reason,
        )

    def _drop_batch(
        self,
        context: _BatchFlushContext,
        *,
        reason: str,
        batch_age_seconds: float | None = None,
        gate_failures: int | None = None,
    ) -> None:
        """Discard a batch whose conversational moment has passed."""
        self.api.logger.info(
            "conversation_joiner.batch_dropped",
            chat_key=context.chat_key,
            reason=reason,
            batch_size=len(context.batch.messages),
            batch_age_seconds=(
                round(batch_age_seconds, 1)
                if batch_age_seconds is not None
                else round(max(0.0, context.now - context.batch.started_at), 1)
            ),
            gate_failures=(
                gate_failures
                if gate_failures is not None
                else context.batch.gate_failures
            ),
        )
        context.state_machine.clear_batch(context.chat_key)
        exit_reason = context.state_machine.check_exit_conditions(
            context.chat_key,
            context.now,
            context.engagement,
        )
        if exit_reason:
            self._exit_engagement(context, exit_reason)

    def _exit_engagement(
        self,
        context: _BatchFlushContext,
        reason: str,
    ) -> None:
        state = context.state_machine.get_state(context.chat_key)
        self.api.logger.info(
            "conversation_joiner.engagement_exit",
            chat_key=context.chat_key,
            reason=reason,
            prev_state=state.state,
        )
        context.state_machine.transition_to_observing(
            context.chat_key,
            context.now,
            reason=reason,
        )

    def _start_window_flush_task(
        self,
        chat_key: str,
        address: ChatAddress,
        cfg: EffectiveJoinerConfig,
        engagement_cfg: EngagementConfig,
        session_id: str,
    ) -> None:
        task = background_task(
            self.api,
            self._window_flush_callback(
                chat_key,
                address,
                cfg,
                engagement_cfg,
                session_id,
            ),
        )
        self._tasks.add(task)
        task.add_done_callback(self._on_task_done)

    async def _window_flush_callback(
        self,
        chat_key: str,
        address: ChatAddress,
        cfg: EffectiveJoinerConfig,
        engagement_cfg: EngagementConfig,
        session_id: str,
    ) -> None:
        """Called by the asyncio timer when the batch window expires."""
        sm = self._sm
        if sm is not None:
            sm.mark_window_timer_fired(chat_key)
        # Run flush under the per-chat-key lock to avoid races.
        lock = self._locks.setdefault(chat_key, asyncio.Lock())
        async with lock:
            await self._flush_batch(chat_key, address, cfg, engagement_cfg, session_id)

    def _reschedule_flush(
        self,
        chat_key: str,
        address: ChatAddress,
        cfg: EffectiveJoinerConfig,
        engagement_cfg: EngagementConfig,
        session_id: str,
        delay_seconds: float,
        *,
        reason: str,
    ) -> None:
        """Reschedule a window flush after a short delay (used when blocked by
        cooldown or active run)."""
        sm = self._sm
        if sm is None:
            return
        state = sm.get_state(chat_key)
        # Only reschedule if still in a state that would flush.
        if state.state not in ("engaged", "cooling"):
            return
        sm.schedule_window_flush(
            chat_key,
            delay_seconds,
            lambda ck=chat_key: self._start_window_flush_task(
                ck, address, cfg, engagement_cfg, session_id
            ),
        )
        self.api.logger.debug(
            "conversation_joiner.flush_rescheduled",
            chat_key=chat_key,
            delay_seconds=round(delay_seconds, 1),
            reason=reason,
        )

    async def _ask_continue_gate(
        self,
        batch: Any,  # ObservedMessageBatch
        chat_key: str,
        cfg: EffectiveJoinerConfig,
        engagement_cfg: EngagementConfig,
        presence: PresenceSnapshot,
    ) -> _GateOutcome:
        """Run the cheaper continue gate on a batch of buffered messages."""
        persona_context = await self._load_persona_context(cfg)
        prompt = self._build_continue_gate_prompt(
            batch,
            chat_key,
            cfg,
            persona_context=persona_context,
            presence=presence,
        )
        try:
            response = await asyncio.wait_for(
                self._gate_chat(
                    _CONTINUE_GATE_SYSTEM_PROMPT,
                    prompt,
                    self._social_turn(
                        chat_key,
                        persona_context,
                        list(self._contexts.get(chat_key, ())) + list(batch.messages),
                        batch.messages[-1].message_id,
                    ),
                    model=engagement_cfg.continue_gate.model,
                    max_tokens=200,
                ),
                timeout=cfg.decision_timeout_seconds,
            )
        except TimeoutError:
            self.api.logger.debug(
                "conversation_joiner.continue_gate_timeout",
                chat_key=chat_key,
            )
            return _GateOutcome(None, "gate_timeout")
        except Exception as exc:  # noqa: BLE001
            self.api.logger.warning(
                "conversation_joiner.continue_gate_failed",
                chat_key=chat_key,
                error=f"{type(exc).__name__}: {exc}",
            )
            return _GateOutcome(None, "gate_failed")
        decision = _parse_decision(response)
        if decision is None:
            self.api.logger.debug(
                "conversation_joiner.continue_gate_parse_failed",
                chat_key=chat_key,
            )
            return _GateOutcome(None, "gate_parse_failed")
        return _GateOutcome(decision)

    def _build_continue_gate_prompt(
        self,
        batch: Any,
        chat_key: str,
        cfg: EffectiveJoinerConfig,
        *,
        persona_context: str = "",
        presence: PresenceSnapshot,
    ) -> str:
        context = _format_context(self._contexts.get(chat_key, ()), cfg)
        lines: list[str] = []
        for msg in batch.messages:
            lines.append(
                render_message_with_context(
                    msg.text, context_from_inbound(msg), role="batch_message"
                )
            )
        batch_text = "\n".join(lines)
        return (
            f"Chat: {chat_key}\n"
            "Bot persona context for judging whether continuing fits:\n"
            f"{persona_context or '(none)'}\n\n"
            f"Recent context:\n{context or '(none)'}\n\n"
            "Recent participation window: "
            f"{presence.observed_messages} human messages, "
            f"{presence.agent_replies} bot replies, "
            f"bot share {presence.bot_share:.0%}. "
            "Avoid speaking again merely to remain visible.\n\n"
            f"Batch of {len(batch.messages)} new messages:\n{batch_text}\n\n"
            "Decide whether the bot should respond now."
        )

    async def _handle_observing_state(
        self,
        event: MessageObserved,
        address: ChatAddress,
        cfg: EffectiveJoinerConfig,
        sm: EngagementStateMachine,
        engagement_cfg: EngagementConfig,
        chat_key: str,
        session_id: str,
        now: float,
        message: InboundMessage,
        keyword_hit: bool,
        poke_hit: bool,
    ) -> None:
        """Run the join gate pipeline when in the observing state."""
        if self._join_blocked(session_id):
            return
        if self._is_debounced(chat_key, cfg, now):
            return
        if self._is_in_cooldown(chat_key, cfg, now):
            return
        if not self._has_hourly_budget(chat_key, cfg, now):
            return
        sample_rate = _select_sample_rate(
            cfg,
            keyword_hit=keyword_hit,
            poke_hit=poke_hit,
        )
        sample_passed, sample_roll = _sample_gate_passes(
            sample_rate,
            self._sample_random,
        )
        if not sample_passed:
            self.api.logger.debug(
                "conversation_joiner.sample_skipped",
                chat_key=chat_key,
                message_id=message.message_id,
                sample_rate=sample_rate,
                sample_roll=round(sample_roll, 6),
                keyword_hit=keyword_hit,
                poke_hit=poke_hit,
            )
            return

        self._last_decision_at[chat_key] = now
        decision = await self._ask_secretary(message, chat_key, cfg)
        if decision is None:
            return
        if not decision.should_join:
            self.api.logger.debug(
                "conversation_joiner.decision_skipped",
                reason="should_join_false",
                chat_key=chat_key,
                confidence=decision.confidence,
            )
            return
        if decision.confidence < cfg.threshold or not decision.reason:
            self.api.logger.debug(
                "conversation_joiner.decision_skipped",
                reason="below_threshold_or_empty_reason",
                chat_key=chat_key,
                confidence=decision.confidence,
                threshold=cfg.threshold,
            )
            return

        # Double-check guards after the async secretary call.
        now = time.monotonic()
        if self._join_blocked(session_id):
            return
        if self._is_in_cooldown(chat_key, cfg, now):
            return
        if not self._has_hourly_budget(chat_key, cfg, now):
            return

        # Transition to joining and request the agent.
        sm.transition_to_joining(chat_key, now)
        instruction = _build_agent_instruction(decision)
        triggered_now = time.monotonic()
        self._last_triggered_at[chat_key] = triggered_now
        self._triggered_at.setdefault(chat_key, []).append(triggered_now)
        state = sm.get_state(chat_key)
        state.last_triggered_at = triggered_now
        state.triggered_timestamps.append(triggered_now)
        self._pending_requests[chat_key] = _PendingRequest(
            requested_at=triggered_now,
            session_id=session_id,
            anchor_id=message.message_id,
        )
        self._start_monitor(
            chat_key,
            session_id,
            timeout=cfg.decision_timeout_seconds * 3,
            interval=cfg.decision_timeout_seconds * 3,
        )

        try:
            await self.api.request_agent_response(
                message,
                session_id=session_id,
                reason=decision.reason,
                instruction=instruction,
                attention_frame=self._build_attention_frame(
                    message,
                    chat_key=chat_key,
                    cfg=cfg,
                    decision=decision,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            self._clear_pending_request(chat_key)
            sm.transition_to_observing(
                chat_key, time.monotonic(), reason="request_failed"
            )
            self.api.logger.warning(
                "conversation_joiner.agent_request_failed",
                chat_key=chat_key,
                session_id=session_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            return

        self.api.logger.info(
            "conversation_joiner.agent_requested",
            chat_key=chat_key,
            session_id=session_id,
            confidence=decision.confidence,
            reason=decision.reason[:200],
            engagement_state="joining",
        )

    async def _on_message_sent(self, event: MessageSent) -> None:
        """Detect agent replies and update engagement state accordingly."""
        if event.payload.delivery_kind != "reply":
            return
        if self._social is not None and event.payload.outbound is not None:
            payload = event.payload
            outbound = event.payload.outbound
            address = address_from_inbound(payload.message)
            await self._social.delivered(
                address.chat_key,
                payload.session_id,
                payload.message.message_id,
                outbound.text,
            )
        sm = self._sm
        if sm is None:
            return

        payload = event.payload
        chat_key = self._pending_chat_key_for_sent(
            payload.message,
            payload.session_id,
        )
        if chat_key is None:
            address = _address_from_message(payload.message)
            if address is None:
                return
            chat_key = address.chat_key

        # MessageObserved and timer flushes already use this lock.  Keep reply
        # feedback in the same serialization boundary so a direct reply cannot
        # replace or clear a batch while its continue gate is running.  Agent
        # requests publish MessageSent before request_agent_response() returns,
        # so waiting on an already-held lock here would self-deadlock the run;
        # defer that feedback until the request releases the lock instead.
        lock = self._locks.setdefault(chat_key, asyncio.Lock())
        if lock.locked():
            task = background_task(
                self.api,
                self._apply_message_sent_feedback(event, chat_key),
            )
            self._tasks.add(task)
            task.add_done_callback(self._on_task_done)
            return
        await self._apply_message_sent_feedback(event, chat_key)

    async def _apply_message_sent_feedback(
        self,
        event: MessageSent,
        chat_key: str,
    ) -> None:
        """Apply visible-reply feedback under the per-chat serialization lock."""
        sm = self._sm
        if sm is None:
            return
        payload = event.payload
        lock = self._locks.setdefault(chat_key, asyncio.Lock())
        async with lock:
            pending_chat_key = self._pending_chat_key_for_sent(
                payload.message,
                payload.session_id,
            )
            if pending_chat_key is None:
                if chat_key in self._pending_requests:
                    return
                self._engage_after_direct_response(payload.message)
                return
            if pending_chat_key != chat_key:
                self.api.logger.warning(
                    "conversation_joiner.sent_feedback_chat_changed",
                    expected_chat_key=chat_key,
                    actual_chat_key=pending_chat_key,
                    session_id=payload.session_id,
                )
                return

            now = time.monotonic()
            state = sm.get_state(chat_key)
            engagement_cfg = effective_group_config(
                self._config,
                chat_key,
            ).engagement

            if state.state == "joining":
                sm.transition_to_engaged(
                    chat_key,
                    now,
                    reply_window_seconds=engagement_cfg.presence.window_seconds,
                )
                self.api.logger.info(
                    "conversation_joiner.engagement_confirmed",
                    chat_key=chat_key,
                    session_id=payload.session_id,
                    state="engaged",
                )
            elif state.state in ("engaged", "cooling"):
                sm.decay_engagement_score(
                    chat_key,
                    now,
                    engagement_cfg,
                )
                sm.reset_low_value_strikes(chat_key)
                sm.update_engagement_score(
                    chat_key,
                    0.8,
                    engagement_cfg.engagement_score_alpha,
                    now,
                )
                sm.record_agent_reply(
                    chat_key,
                    now,
                    max_age_seconds=engagement_cfg.presence.window_seconds,
                )
                if state.state == "engaged":
                    sm.transition_to_cooling(chat_key, now)

            self._clear_pending_request(chat_key)

    def _engage_after_direct_response(self, message: InboundMessage) -> None:
        """Treat a visible reactive group reply as participation.

        Mention-triggered messages are emitted as ``MessageReceived`` rather
        than ``MessageObserved``, so the joiner never sees them on its normal
        observation path. Once the router has sent a visible reply, refresh the
        group engagement state and remember the triggering message. This keeps
        the bot attentive to natural follow-ups instead of immediately falling
        back to random observing.
        """
        sm = self._sm
        sender = message.sender_context
        if (
            sm is None
            or not message.is_group
            or _is_command(message)
            or (sender is not None and (sender.is_self or sender.is_bot))
        ):
            return
        address = _address_from_message(message)
        if address is None:
            return
        chat_key = address.chat_key
        cfg = effective_group_config(self._config, chat_key)
        if not cfg.enabled or not cfg.engagement.enabled:
            return

        message_id = message.message_id
        if (
            message_id
            and self._last_direct_engaged_message_id.get(chat_key) == message_id
        ):
            # Streaming output may publish MessageSent more than once for the
            # same inbound trigger. Do not reset the batch repeatedly.
            sm.get_state(chat_key).last_agent_reply_at = time.monotonic()
            return
        if message_id:
            self._last_direct_engaged_message_id[chat_key] = message_id

        now = time.monotonic()
        previous_state = sm.get_state(chat_key).state
        self._remember_context(chat_key, message, cfg)
        sm.record_observation(
            chat_key,
            now,
            max_age_seconds=_observation_retention_seconds(cfg.engagement),
        )
        sm.transition_to_engaged(
            chat_key,
            now,
            reply_window_seconds=cfg.engagement.presence.window_seconds,
        )
        if previous_state in ("engaged", "cooling"):
            sm.transition_to_cooling(chat_key, now)
        sm.reset_low_value_strikes(chat_key)
        sm.update_engagement_score(
            chat_key,
            0.8,
            cfg.engagement.engagement_score_alpha,
            now,
        )
        self.api.logger.info(
            "conversation_joiner.direct_trigger_engaged",
            chat_key=chat_key,
            message_id=message_id,
        )

    def _start_monitor(
        self,
        chat_key: str,
        session_id: str,
        *,
        timeout: float,
        interval: float,
    ) -> None:
        """Start or replace the NO_REPLY monitor for one chat."""
        self._cancel_monitor(chat_key)
        monitor = background_task(
            self.api,
            self._monitor_agent_run(
                chat_key,
                session_id,
                timeout=timeout,
                interval=interval,
            ),
        )
        self._monitor_tasks[chat_key] = monitor
        self._tasks.add(monitor)
        monitor.add_done_callback(
            lambda task, ck=chat_key: self._on_monitor_done(ck, task)
        )

    def _on_monitor_done(self, chat_key: str, task: asyncio.Task[None]) -> None:
        if self._monitor_tasks.get(chat_key) is task:
            self._monitor_tasks.pop(chat_key, None)
        self._on_task_done(task)

    def _cancel_monitor(self, chat_key: str) -> None:
        monitor = self._monitor_tasks.pop(chat_key, None)
        if monitor is not None and not monitor.done():
            monitor.cancel()

    def _clear_pending_request(
        self,
        chat_key: str,
        *,
        cancel_monitor: bool = True,
    ) -> None:
        self._pending_requests.pop(chat_key, None)
        if cancel_monitor:
            self._cancel_monitor(chat_key)

    def _pending_chat_key_for_sent(
        self,
        message: InboundMessage,
        session_id: str,
    ) -> str | None:
        address = _address_from_message(message)
        if address is not None:
            chat_key = address.chat_key
            pending = self._pending_requests.get(chat_key)
            # New hosts retain the originating inbound. Legacy self-echo
            # events carried only the bot message and the session instead.
            if pending and not (
                message.sender_context and message.sender_context.is_self
            ):
                if message.message_id != pending.anchor_id:
                    return None
            if pending is not None and (
                not session_id or pending.session_id == session_id
            ):
                return chat_key
            if pending is not None and session_id:
                active_session_id = self._resolve_active_session_id(
                    address,
                    fallback=chat_key,
                )
                if active_session_id == session_id:
                    return chat_key

        if address is None and session_id:
            for chat_key, pending in self._pending_requests.items():
                if (
                    pending.session_id == session_id
                    and message.message_id == pending.anchor_id
                ):
                    return chat_key

        return None

    async def _monitor_agent_run(
        self,
        chat_key: str,
        session_id: str,
        timeout: float,
        interval: float,
    ) -> None:
        """Wait for an agent run to complete, then detect NO_REPLY.

        The monitor keeps polling while the run is active.  It is cancelled
        immediately when a matching MessageSent confirms a visible reply.
        """
        await asyncio.sleep(timeout)
        sm = self._sm
        if sm is None:
            return

        while chat_key in self._pending_requests and self._proactive_active(session_id):
            await asyncio.sleep(interval)

        pending = self._pending_requests.get(chat_key)
        if pending is None:
            return

        now = time.monotonic()
        state = sm.get_state(chat_key)
        updated = self._run_status(session_id).get("updated_message_ids", ())
        if any(m.message_id in updated for m in pending.batch):
            # A successful silent correction is not a low-value reply. The
            # remainder still has its original expiry and participation budget.
            self._clear_pending_request(chat_key, cancel_monitor=False)
            cfg = effective_group_config(self._config, chat_key)
            address = ChatAddress.parse(chat_key)
            if (
                state.episode_id != pending.episode_id
                or state.state not in ("engaged", "cooling")
                or now - pending.batch_started
                >= cfg.engagement.batching.max_batch_age_seconds
                or self._resolve_active_session_id(address, fallback=session_id)
                != session_id
            ):
                return
            remaining = [m for m in pending.batch if m.message_id not in updated]
            if remaining:
                batch = sm.get_batch(chat_key)
                later = list(batch.messages) if batch else []
                sm.clear_batch(chat_key)
                for message in [*remaining, *later]:
                    sm.append_to_batch(chat_key, message, cfg.engagement, now)
                batch = sm.get_batch(chat_key)
                if batch:
                    batch.started_at = pending.batch_started
                self._reschedule_flush(
                    chat_key,
                    address,
                    cfg,
                    cfg.engagement,
                    session_id,
                    cfg.engagement.batching.window_seconds,
                    reason="remaining_messages",
                )
            return

        if state.state == "joining":
            engagement_cfg = effective_group_config(self._config, chat_key).engagement
            sm.transition_to_observing(chat_key, now, reason="agent_no_reply")
            sm.update_engagement_score(
                chat_key,
                0.1,
                engagement_cfg.engagement_score_alpha,
                now,
            )
            self.api.logger.info(
                "conversation_joiner.no_reply_detected",
                chat_key=chat_key,
                session_id=session_id,
                from_state="joining",
            )
        elif state.state in ("engaged", "cooling"):
            engagement_cfg = effective_group_config(self._config, chat_key).engagement
            sm.decay_engagement_score(
                chat_key,
                now,
                engagement_cfg,
            )
            sm.increment_low_value_strike(chat_key)
            sm.update_engagement_score(
                chat_key,
                0.1,
                engagement_cfg.engagement_score_alpha,
                now,
            )
            self.api.logger.debug(
                "conversation_joiner.no_reply_detected",
                chat_key=chat_key,
                session_id=session_id,
                from_state=state.state,
            )

        self._clear_pending_request(chat_key, cancel_monitor=False)

    def _remember_context(
        self,
        chat_key: str,
        message: InboundMessage,
        cfg: EffectiveJoinerConfig,
    ) -> None:
        text = message.text.strip()
        if not text:
            return
        entries = self._contexts.setdefault(chat_key, deque())
        if (
            entries
            and message.message_id
            and entries[-1].message_id == message.message_id
        ):
            return
        entries.append(message)
        while len(entries) > cfg.max_context_messages:
            entries.popleft()

    def _build_attention_frame(
        self,
        anchor: InboundMessage,
        *,
        chat_key: str,
        cfg: EffectiveJoinerConfig,
        decision: _SecretaryDecision,
    ) -> AttentionFrame:
        selected = _select_context_entries(self._contexts.get(chat_key, ()), cfg)
        episode_id = ""
        if self._sm is not None:
            episode_id = self._sm.get_state(chat_key).episode_id
        if not episode_id:
            # Engagement-disabled mode still represents a bounded one-shot
            # attention episode, even though no state remains active afterward.
            episode_id = uuid4().hex
        return AttentionFrame(
            trigger_kind="proactive_join",
            episode_id=episode_id,
            anchor_message_id=anchor.message_id,
            messages=tuple(selected),
            reason=decision.reason,
            focus=decision.focus,
            reply_to_message_id=(decision.reply_anchor_message_id or None),
            max_chars=cfg.max_context_chars,
        )

    def _prefilter_skip_reason(
        self,
        message: InboundMessage,
        cfg: EffectiveJoinerConfig,
        *,
        keyword_hit: bool,
        poke_hit: bool = False,
    ) -> str:
        sender = message.sender_context
        if sender is not None and (sender.is_self or sender.is_bot):
            return "bot_or_self"
        text = message.text.strip()
        if not text:
            return "empty_text"
        if cfg.prefilter.ignore_mentions and message.mentions_bot:
            return "mention"
        if cfg.prefilter.ignore_commands and _is_command(message):
            return "command"
        # Keyword and poke messages bypass the min-length floor: their signal is
        # carried by the classification, not by text length.
        if (
            len(text) < cfg.prefilter.min_text_chars
            and not keyword_hit
            and not poke_hit
        ):
            return "too_short"
        return ""

    async def _ask_secretary(
        self,
        message: InboundMessage,
        chat_key: str,
        cfg: EffectiveJoinerConfig,
    ) -> _SecretaryDecision | None:
        persona_context = await self._load_persona_context(cfg)
        prompt = self._build_secretary_prompt(
            message,
            chat_key,
            cfg,
            persona_context=persona_context,
        )
        try:
            response = await asyncio.wait_for(
                self._gate_chat(
                    _SECRETARY_SYSTEM_PROMPT,
                    prompt,
                    self._social_turn(
                        chat_key,
                        persona_context,
                        list(self._contexts.get(chat_key, ())) + [message],
                        message.message_id,
                    ),
                    model=cfg.model,
                    max_tokens=300,
                ),
                timeout=cfg.decision_timeout_seconds,
            )
        except TimeoutError:
            self.api.logger.debug(
                "conversation_joiner.secretary_timeout",
                chat_key=chat_key,
                timeout=cfg.decision_timeout_seconds,
            )
            return None
        except Exception as exc:  # noqa: BLE001
            self.api.logger.warning(
                "conversation_joiner.secretary_failed",
                chat_key=chat_key,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None

        decision = _parse_decision(response)
        if decision is None:
            self.api.logger.debug(
                "conversation_joiner.secretary_parse_failed",
                chat_key=chat_key,
            )
        return decision

    def _build_secretary_prompt(
        self,
        message: InboundMessage,
        chat_key: str,
        cfg: EffectiveJoinerConfig,
        *,
        persona_context: str = "",
    ) -> str:
        context = _format_context(self._contexts.get(chat_key, ()), cfg)
        current_message = render_message_with_context(
            message.text, context_from_inbound(message), role="user"
        )
        return (
            f"Chat: {chat_key}\n"
            f"Threshold: {cfg.threshold}\n"
            f"Cooldown seconds: {cfg.cooldown_seconds}\n"
            "Bot persona context for judging whether joining fits the main "
            f"agent, not for drafting the reply:\n{persona_context or '(none)'}\n\n"
            f"Recent context:\n{context or '(none)'}\n\n"
            f"Current message:\n{current_message}\n\n"
            "Decide whether the main bot should naturally join now."
        )

    async def _load_persona_context(self, cfg: EffectiveJoinerConfig) -> str:
        persona_cfg = cfg.persona_context
        if (
            not persona_cfg.enabled
            or persona_cfg.max_chars <= 0
            or not persona_cfg.files
        ):
            return ""

        now = time.monotonic()
        cached = self._persona_context_cache
        if (
            cached is not None
            and persona_cfg.cache_ttl_seconds > 0
            and now - cached.loaded_at < persona_cfg.cache_ttl_seconds
        ):
            return cached.text

        async with self._persona_context_lock:
            cached = self._persona_context_cache
            now = time.monotonic()
            if (
                cached is not None
                and persona_cfg.cache_ttl_seconds > 0
                and now - cached.loaded_at < persona_cfg.cache_ttl_seconds
            ):
                return cached.text

            text = await self._read_persona_context_files(cfg)
            self._persona_context_cache = _PersonaContextCache(
                text=text,
                loaded_at=time.monotonic(),
            )
            self.api.logger.debug(
                "conversation_joiner.persona_context_loaded",
                file_count=len(persona_cfg.files),
                char_count=len(text),
            )
            return text

    async def _read_persona_context_files(self, cfg: EffectiveJoinerConfig) -> str:
        persona_cfg = cfg.persona_context
        remaining = persona_cfg.max_chars
        parts: list[str] = []
        for path in persona_cfg.files:
            clean_path = path.strip()
            if not clean_path or remaining <= 0:
                continue
            try:
                raw = await self.api.workspace_read(clean_path)
            except Exception as exc:  # noqa: BLE001
                self.api.logger.debug(
                    "conversation_joiner.persona_context_file_skipped",
                    path=clean_path,
                    error=f"{type(exc).__name__}: {exc}",
                )
                continue

            content = str(raw or "").strip()
            if not content:
                continue
            block = f"### {clean_path}\n{content}\n"
            if len(block) > remaining:
                block = block[:remaining]
            parts.append(block)
            remaining -= len(block)
        return "\n".join(parts).strip()

    def _is_debounced(
        self,
        chat_key: str,
        cfg: EffectiveJoinerConfig,
        now: float,
    ) -> bool:
        last = self._last_decision_at.get(chat_key)
        return (
            last is not None
            and cfg.debounce_seconds > 0
            and now - last < cfg.debounce_seconds
        )

    def _is_in_cooldown(
        self,
        chat_key: str,
        cfg: EffectiveJoinerConfig,
        now: float,
    ) -> bool:
        last = self._last_triggered_at.get(chat_key)
        return (
            last is not None
            and cfg.cooldown_seconds > 0
            and now - last < cfg.cooldown_seconds
        )

    def _has_hourly_budget(
        self,
        chat_key: str,
        cfg: EffectiveJoinerConfig,
        now: float,
    ) -> bool:
        if cfg.max_triggers_per_hour <= 0:
            return False
        recent = [ts for ts in self._triggered_at.get(chat_key, []) if now - ts < 3600]
        self._triggered_at[chat_key] = recent
        return len(recent) < cfg.max_triggers_per_hour

    def _resolve_active_session_id(
        self,
        address: ChatAddress,
        *,
        fallback: str,
    ) -> str:
        resolver = getattr(self.api, "get_active_session_id", None)
        if not callable(resolver):
            return fallback
        try:
            resolved = resolver(address)
        except Exception:  # noqa: BLE001
            return fallback
        return str(resolved or fallback)

    def _run_status(self, session_id: str) -> dict[str, Any]:
        try:
            return self.api.get_session_run_status(session_id)
        except Exception:  # noqa: BLE001
            return {}

    def _join_blocked(self, session_id: str) -> bool:
        """Whether the host would block a new proactive decision."""
        status = self._run_status(session_id)
        return not status.get("can_join", not status.get("active"))

    def _proactive_active(self, session_id: str) -> bool:
        status = self._run_status(session_id)
        return bool(status.get("proactive_active", status.get("active")))

    async def _status_provider(self, *, session_id: str, chat_key: str) -> str | None:
        """Return engagement state info for /status."""
        sm = self._sm
        if sm is None:
            return None
        state = sm._states.get(chat_key)
        if state is None:
            return None
        cfg = effective_group_config(self._config, chat_key)
        if not cfg.engagement.enabled:
            return None
        sm.decay_engagement_score(chat_key, time.monotonic(), cfg.engagement)
        lines = ["💬 Engagement", f"State: {state.state}"]
        if state.state not in ("observing",):
            lines.append(f"Score: {state.engagement_score:.2f}")
            lines.append(f"Low-value strikes: {state.low_value_strikes}")
            batch = sm.get_batch(chat_key)
            batch_count = len(batch.messages) if batch else 0
            lines.append(f"Batch messages: {batch_count}")
            lines.append(
                f"Pending request: {'yes' if chat_key in self._pending_requests else 'no'}"
            )
        return "\n".join(lines)


_SECRETARY_SYSTEM_PROMPT = (
    "You are a cheap conversation gate for a group-chat bot. Decide only whether "
    "the main agent should naturally join the current topic. You do not write "
    "the final message. Return only valid JSON with keys: should_join boolean, "
    "confidence number from 0 to 1, reason string, entry_style string, focus "
    "string. Prefer false unless joining is timely and useful.\n\n"
    + MESSAGE_CONTEXT_INSTRUCTION
)

_CONTINUE_GATE_SYSTEM_PROMPT = (
    "You are a cheap conversation continuation gate for a group-chat bot that is "
    "already engaged in a topic. You receive a batch of recent messages and decide "
    "whether the bot should respond NOW. The bot has already joined; you only "
    "decide timing. Return only valid JSON with keys: should_join boolean, "
    "confidence number from 0 to 1, reason string, entry_style string, focus "
    "string, reply_mode string, reply_anchor_message_id string. reply_mode must "
    "be direct_reply, group_comment, or no_reply. Use direct_reply when the bot "
    "should answer one specific batch message and set reply_anchor_message_id to "
    "that message id. Use group_comment for an ambient contribution to the whole "
    "batch and leave reply_anchor_message_id empty. Prefer false unless the batch "
    "contains something the bot should directly address.\n\n"
    + MESSAGE_CONTEXT_INSTRUCTION
)


def _address_from_message(message: InboundMessage) -> ChatAddress | None:
    if not message.is_group:
        return None
    address = address_from_inbound(message)
    if not address.is_typed or address.target_type != "group":
        return None
    return address


def _synthesize_poke_message(
    payload: PokePayload,
    text_template: str,
) -> InboundMessage:
    """Build a tagged InboundMessage from a group PokeEvent.

    The poke becomes an ordinary ambient message carrying a ``poke`` marker (in
    ``extra_tags`` and ``raw_event``) so it flows through the existing gate and
    batching unchanged. ``mentions_bot`` is deliberately ``False`` so the
    engaged-state ``flush_on_mention`` path does not treat it as a strong signal.
    """
    channel = payload.chat_address.channel or "milky"
    group_id = payload.group_id or payload.chat_address.target_id
    poker = payload.user_id
    # Persisted/social evidence uses epoch time; monotonic time is only for timers.
    now = time.time()
    text = text_template.format(poker=poker)
    raw: dict[str, Any] = {"poke": True, "scene": payload.scene}
    raw.update(payload.raw)
    return InboundMessage(
        message_id=f"poke:{poker}:{uuid4().hex}",
        platform=channel,
        chat_id=group_id,
        user_id=poker,
        text=text,
        raw_event=raw,
        is_group=True,
        timestamp=now,
        chat_context=ChatContext(
            platform=channel,
            chat_type="group",
            platform_chat_id=group_id,
        ),
        sender_context=SenderContext(
            display_name="",
            platform_user_id=poker,
            is_self=False,
            is_bot=False,
        ),
        message_context=MessageContext(
            timestamp=now,
            channel=channel,
            chat_type="group",
            chat_id=group_id,
            sender_id=poker,
            extra_tags=("poke",),
        ),
        mentions_bot=False,
    )


def _is_command(message: InboundMessage) -> bool:
    prefix = message.command_prefix or "/"
    return bool(prefix and message.text.lstrip().startswith(prefix))


def _has_keyword_hint(text: str, hints: list[str]) -> bool:
    lowered = text.lower()
    return any(hint.lower() in lowered for hint in hints if hint)


def _is_poke_message(message: InboundMessage) -> bool:
    """Return True for synthesized poke messages (tagged via ``extra_tags``)."""
    ctx = message.message_context
    return ctx is not None and "poke" in ctx.extra_tags


def _select_sample_rate(
    cfg: EffectiveJoinerConfig,
    *,
    keyword_hit: bool,
    poke_hit: bool,
) -> float:
    """Pick the pre-secretary sample rate by input class.

    Three tiers: poke (weak signal, lowest) < ambient < keyword. Poke is only
    eligible when ``enable_poke`` is on; otherwise it falls back to ambient so a
    stray tagged message is never silently gated to zero.
    """
    if poke_hit and cfg.prefilter.enable_poke:
        return cfg.prefilter.poke_sample_rate
    if keyword_hit:
        return cfg.prefilter.keyword_sample_rate
    return cfg.prefilter.sample_rate


def _sample_gate_passes(
    sample_rate: float,
    random_fn: Callable[[], float],
) -> tuple[bool, float]:
    if sample_rate >= 1.0:
        return True, 0.0
    if sample_rate <= 0.0:
        return False, 1.0
    roll = random_fn()
    return roll < sample_rate, roll


def _format_context(
    entries: Iterable[InboundMessage],
    cfg: EffectiveJoinerConfig,
) -> str:
    selected = _select_context_entries(entries, cfg)
    lines: list[str] = []
    remaining = cfg.max_context_chars
    for entry in selected:
        line = render_message_with_context(
            entry.text,
            context_from_inbound(entry),
            role="batch_message",
            max_chars=remaining,
        )
        lines.append(line)
        remaining -= len(line) + 1
        if remaining <= 0:
            break
    return "\n".join(lines)


def _select_context_entries(
    entries: Iterable[InboundMessage],
    cfg: EffectiveJoinerConfig,
) -> list[InboundMessage]:
    candidates = list(entries)[-cfg.max_context_messages :]
    selected_reversed: list[InboundMessage] = []
    remaining = cfg.max_context_chars
    for entry in reversed(candidates):
        line_size = (
            len(
                render_message_with_context(
                    entry.text,
                    context_from_inbound(entry),
                    role="batch_message",
                )
            )
            + 1
        )
        if line_size > remaining and selected_reversed:
            break
        selected_reversed.append(entry)
        remaining -= min(line_size, remaining)
        if remaining <= 0:
            break
    selected_reversed.reverse()
    return selected_reversed


def _parse_decision(content: str) -> _SecretaryDecision | None:
    payload = _extract_json_object(content)
    if not payload:
        return None
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return _SecretaryDecision(
        should_join=_coerce_bool(data.get("should_join")),
        confidence=_coerce_float(data.get("confidence")),
        reason=str(data.get("reason") or "").strip(),
        entry_style=str(data.get("entry_style") or "").strip(),
        focus=str(data.get("focus") or "").strip(),
        reply_mode=str(data.get("reply_mode") or "").strip(),
        reply_anchor_message_id=str(data.get("reply_anchor_message_id") or "").strip(),
    )


def _extract_json_object(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    if text.startswith("{") and text.endswith("}"):
        return text
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    return match.group(0) if match else ""


def _coerce_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1"}
    return False


def _observation_retention_seconds(config: EngagementConfig) -> float:
    """Keep enough observations for both exit and presence windows."""
    return max(
        config.exit_gate.activity_window_seconds,
        config.presence.window_seconds if config.presence.enabled else 0.0,
    )


def _effective_continue_threshold(
    base_threshold: float,
    engagement: EngagementConfig,
    presence: PresenceSnapshot,
    *,
    has_direct_signal: bool,
) -> float:
    """Raise the reply bar when the bot already occupies too much airtime."""
    presence_config = engagement.presence
    if (
        not presence_config.enabled
        or has_direct_signal
        or presence.bot_share <= presence_config.comfortable_bot_share
    ):
        return base_threshold
    available_share = max(1e-9, 1.0 - presence_config.comfortable_bot_share)
    excess_ratio = min(
        1.0,
        (presence.bot_share - presence_config.comfortable_bot_share) / available_share,
    )
    return min(
        1.0,
        base_threshold + presence_config.max_threshold_penalty * excess_ratio,
    )


def _coerce_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _build_agent_instruction(decision: _SecretaryDecision) -> str:
    parts = [
        "You are joining the group conversation proactively. Do not imply that "
        "a user directly summoned you.",
        f"Secretary reason: {decision.reason}",
    ]
    if decision.entry_style:
        parts.append(f"Suggested entry style: {decision.entry_style}")
    if decision.focus:
        parts.append(f"Focus: {decision.focus}")
    parts.append("Keep it short. If the moment has passed, reply NO_REPLY.")
    return "\n".join(parts)


def _build_continue_agent_instruction(
    decision: _SecretaryDecision,
    batch: Any,
) -> str:
    parts = [
        "You are continuing in an ongoing group conversation. The bot was already "
        "engaged and the system collected recent messages that may warrant a response.",
        f"Continue gate reason: {decision.reason}",
    ]
    if decision.focus:
        parts.append(f"Focus: {decision.focus}")
    parts.append(
        f"The batch contains {len(batch.messages)} recent messages. "
        "Respond to what's relevant. If the moment has passed, reply NO_REPLY."
    )
    return "\n".join(parts)


def _select_batch_reply_anchor(
    batch: Any,
    decision: _SecretaryDecision,
) -> tuple[InboundMessage, str | None]:
    messages = list(batch.messages)
    fallback = messages[-1]
    by_id = {msg.message_id: msg for msg in messages if msg.message_id}
    mode = decision.reply_mode.strip().lower()
    anchor_id = decision.reply_anchor_message_id.strip()

    if mode == "direct_reply":
        if anchor_id and anchor_id in by_id:
            return by_id[anchor_id], anchor_id
        if not anchor_id and len(messages) == 1 and fallback.message_id:
            return fallback, fallback.message_id
        return fallback, ""

    if mode == "group_comment" or mode == "no_reply":
        return fallback, ""

    if anchor_id and anchor_id in by_id:
        return by_id[anchor_id], anchor_id

    return fallback, ""


def _build_engaged_batch_instruction(batch: Any) -> str:
    return (
        "You are continuing in an ongoing group conversation. The system collected "
        f"{len(batch.messages)} recent messages that may warrant a response. "
        "Respond to what's relevant. If the moment has passed, reply NO_REPLY."
    )
