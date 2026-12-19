"""Cross-path group attention. All tools and chat deliveries stay in memory."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace

import pytest

from nahida_bot.agent.group_reply import UPDATE_WORK
from nahida_bot.agent.providers import ProviderResponse, ToolCall
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.context import SessionContext
from nahida_bot.core.events import (
    AgentResponseRequested,
    AgentResponseRequestPayload,
    MessageObserved,
    MessagePayload,
    MessageSent,
)
from nahida_bot.core.task_runtime.slices import Phase, SessionLane, WorkItem
from nahida_bot.plugins.conversation_joiner.config import InnerThoughtsConfig
from nahida_bot.plugins.conversation_joiner.plugin import _PendingRequest
from nahida_bot.plugins.conversation_joiner.social import SocialContinuity, SocialTurn
from nahida_bot.plugins.conversation_joiner.state import ObservedMessageBatch

from .test_conversation_joiner_plugin import (
    _JoinerAPI,
    _drain_plugin_tasks,
    _event_for_group,
    _load_engaged_plugin,
)
from .test_pending_message_batch import SESSION_ID, _finish_runs, _message, _publish
from .test_session_slices import msg, scenario

ADDRESS = ChatAddress("test", "group", "c1")


async def observe(bus, message, **scope):
    result = await bus.publish(
        MessageObserved(
            payload=MessagePayload(message=message, session_id=SESSION_ID, **scope),
            source="test",
        )
    )
    assert not result.failures


async def join(bus, anchor, *others):
    return await bus.publish(
        AgentResponseRequested(
            payload=AgentResponseRequestPayload(
                message=anchor,
                session_id=SESSION_ID,
                chat_address=ADDRESS,
                requester_plugin_id="conversation-joiner",
                reason="worth attention",
                observed_messages=(*others, anchor),
            ),
            source="test",
        )
    )


def choose(target, *ids, action="amend", **kw):
    return ToolCall(
        "control",
        UPDATE_WORK,
        {
            "work_id": target.key,
            "source_message_ids": list(ids),
            "action": action,
            **kw,
        },
    )


async def test_short_tool_observations_join_next_decision_without_individual_calls():
    async with scenario() as case:
        model, memory, router, bus, tracker, channel, started, gates, executions = case
        await _publish(bus, msg("alice"))
        await started[0].wait()
        target = tracker.get(SESSION_ID).work
        before = len(model.calls)
        for i in range(30):
            await observe(bus, _message(str(i), "weather", "bob"))
        for mid, text in (("wide", "landscape"), ("night", "at night")):
            await observe(bus, _message(mid, text, "alice"))
        assert len(model.calls) == before and target.revision == 0
        original = model._chat_impl
        choices = []

        async def chat(*, messages, tools, **kwargs):
            selector = next((t for t in tools if t.name == UPDATE_WORK), None)
            if selector:
                choices.append(selector)
                assert "landscape" in next(
                    m.content for m in messages if m.source == "session_updates"
                )
                return ProviderResponse("private", [choose(target, "night", "wide")])
            return await original(messages=messages, tools=tools, **kwargs)

        model._chat_impl = chat
        gates[0].set()
        await _finish_runs(router)
        assert len(choices) == 1
        assert target.changes == ["landscape\nat night"] and target.revision == 1
        assert executions == [("alice", 0)]
        assert [m.text for _, m in channel.sent] == ["reply to alice"]
        assert "Latest corrections" in next(
            m.content for m in model.calls[-1][1] if m.source == "user_input"
        )
        assert not any(UPDATE_WORK in t.content for t in memory.sessions[SESSION_ID])
        assert (await join(bus, _message("wide", "landscape", "alice"))).failures


@pytest.mark.parametrize("direct", [False, True])
async def test_long_tool_can_be_corrected_before_return_with_no_duplicate_reply(direct):
    async with scenario(parallel=2, safe=False) as case:
        model, _, router, bus, tracker, channel, started, gates, calls = case
        await _publish(bus, msg("alice"))
        await started[0].wait()
        target = tracker.get(SESSION_ID).work
        assert router.get_session_run_status(SESSION_ID)["can_join"]
        anchor = replace(_message("wide", "landscape", "alice"), mentions_bot=direct)
        original = model._chat_impl
        seen = []

        async def chat(*, messages, tools, **kwargs):
            if any(t.name == UPDATE_WORK for t in tools):
                seen.append(messages)
                if not direct:
                    assert [t.name for t in tools] == [UPDATE_WORK]
                assert not router.get_session_run_status(SESSION_ID)["can_join"]
                return ProviderResponse(
                    "draft",
                    [
                        choose(
                            target,
                            "wide",
                            reply="OK" if direct else "unwanted acknowledgement",
                        )
                    ],
                )
            return await original(messages=messages, tools=tools, **kwargs)

        model._chat_impl = chat
        if direct:
            await _publish(bus, anchor)
        else:
            await observe(bus, anchor)
            assert not (await join(bus, anchor)).failures
        await tracker.all_runs[-1].task
        assert len(seen) == 1 and target.revision == 1
        assert target.phase == Phase.WAITING_TOOLS and target.changes == ["landscape"]
        assert [m.text for _, m in channel.sent] == (["OK"] if direct else [])
        gates[0].set()
        await _finish_runs(router)
        assert calls == [("alice", 0)]
        assert "request_updated" in model.calls[-1][1][-1].content
        assert "receipt alice" in model.calls[-1][1][-2].content
        assert channel.sent[-1][1].text == "reply to alice"


@pytest.mark.parametrize("action", ["hold", "stop"])
async def test_silent_control_does_not_announce_or_leak_a_draft(action):
    async with scenario(safe=False) as case:
        model, _, router, bus, tracker, channel, started, gates, calls = case
        await _publish(bus, msg("alice"))
        await started[0].wait()
        target = tracker.get(SESSION_ID).work
        anchor = _message("pause", "wait", "alice")
        await observe(bus, anchor)
        attempts = []

        async def chat(*, messages, tools, **kwargs):
            if any(t.name == UPDATE_WORK for t in tools):
                return ProviderResponse(
                    "internal", [choose(target, "pause", action=action)]
                )
            if not attempts:
                attempts.append(1)
                return ProviderResponse("draft", [ToolCall("late", "slow", {"idx": 0})])
            assert "delivery_held" in messages[-1].content
            return ProviderResponse("sensitive")

        model._chat_impl = chat
        assert not (await join(bus, anchor)).failures
        await tracker.all_runs[-1].task
        assert target.stop.is_set() == (action == "stop")
        assert target.held == (action == "hold")
        gates[0].set()
        await _finish_runs(router)
        assert not channel.sent and calls == [("alice", 0)]
        assert bool(attempts) == (action == "hold")


@pytest.mark.parametrize("quick_reply", [False, True])
async def test_other_participant_can_chat_while_waiting_but_cannot_steer(quick_reply):
    async with scenario(reply_first=quick_reply) as case:
        model, _, router, bus, tracker, channel, started, gates, calls = case
        await _publish(bus, msg("alice"))
        await started[0].wait()
        target = tracker.get(SESSION_ID).work
        original = model._chat_impl
        exposed = []

        async def chat(*, messages, tools, **kwargs):
            exposed.extend(t.name for t in tools or [])
            return await original(messages=messages, tools=tools, **kwargs)

        model._chat_impl = chat
        anchor = _message("b1", "cancel Alice's download", "bob")
        await observe(bus, anchor)
        assert not (await join(bus, anchor)).failures
        await tracker.all_runs[-1].task
        assert channel.sent[0][1].text == "reply to bob"
        assert exposed == []
        assert target.revision == 0 and not target.stop.is_set()
        gates[0].set()
        await _finish_runs(router)
        assert len(calls) == 1 and channel.sent[-1][1].text == "reply to alice"
        assert target.lane.attention.choices(target) == ()


async def test_gate_blocked_during_decision_delivery_and_at_capacity():
    async with scenario(reply_first=False) as case:
        model, _, router, bus, tracker, _, started, gates, _ = case
        model.model_gate.clear()
        await _publish(bus, msg("alice"))
        await model.model_started.wait()
        assert not router.get_session_run_status(SESSION_ID)["can_join"]
        assert (await join(bus, msg("bob"))).failures
        model.model_gate.set()
        await started[0].wait()
        target = tracker.get(SESSION_ID).work
        target.phase = Phase.DELIVERING
        assert not router.get_session_run_status(SESSION_ID)["can_join"]
        target.phase = Phase.WAITING_TOOLS
        router._config.group_max_active_runs = 1
        assert (await join(bus, msg("bob"))).failures and not router._pending
        gates[0].set()
        await _finish_runs(router)


def evidence_setup():
    lane = SessionLane()
    ctx = SessionContext(
        "test", "c1", SESSION_ID, authenticated_account_key="test:user:alice"
    )
    target = WorkItem(lane, ctx.actor_account_key, ("task",), asyncio.Event())
    target.initial_ids = frozenset({"task", "m1", "m2"})
    lane.attention.start(target, ctx)
    return lane.attention, ctx, target


@pytest.mark.parametrize(
    "field",
    [
        "authenticated_account_key",
        "session_id",
        "credential_id",
        "workspace_id",
        "reply_route",
        "transport_address",
        "conversation_id",
    ],
)
def test_scope_mismatch_cannot_be_corrected_by_a_model(field):
    attention, ctx, target = evidence_setup()
    attention.observe(
        _message("m1", "cancel", "alice"),
        replace(ctx, **{field: "other"}),
        time.perf_counter(),
    )
    assert not attention.choices(target)


@pytest.mark.parametrize(
    "stale", ["manual", "finished", "stopped", "invalid", "unseen", "expired"]
)
def test_recheck_snapshot_when_model_returns(stale):
    attention, ctx, target = evidence_setup()
    attention.observe(_message("m1", "wide", "alice"), ctx, time.perf_counter())
    choices = attention.choices(target)
    assert choices
    if stale == "manual":
        assert target.amend("newer")
    elif stale == "finished":
        attention.finish(target)
    elif stale == "stopped":
        target.stop.set()
    elif stale == "invalid":
        target.invalidated = True
    elif stale == "expired":
        target.attention_ttl = 0
    else:
        target.initial_ids = frozenset({"task"})
    assert not attention.apply(target, choices, choose(target, "m1").arguments)
    assert "wide" not in target.changes


def test_hold_release_and_concurrent_sources_are_consumed_once_each():
    attention, ctx, target = evidence_setup()
    attention.observe(_message("m1", "hold", "alice"), ctx, time.perf_counter())
    choices = attention.choices(target)
    attention.observe(_message("m2", "send now", "alice"), ctx, time.perf_counter())
    assert not attention.apply(target, choices, choose(target, "m2").arguments)
    assert not attention.apply(target, choices, choose(target, "m1", "m1").arguments)
    assert attention.apply(
        target, choices, choose(target, "m1", action="hold").arguments
    )
    assert target.held and not attention.apply(
        target, choices, choose(target, "m1").arguments
    )
    assert attention.apply(
        target,
        attention.choices(target),
        choose(target, "m2", action="resume").arguments,
    )
    assert not target.held and target.revision == 2 and not attention.choices(target)


async def test_joiner_filters_only_consumed_messages_and_uses_real_anchor():
    api = _JoinerAPI(['{"should_join":true,"confidence":0.99,"reason":"chat"}'])
    status = {
        "active": True,
        "can_join": True,
        "proactive_active": False,
        "handled_message_ids": ["other"],
        "group_work": [{"message_id": "anchor", "phase": "waiting_tools"}],
    }
    api.get_session_run_status = lambda _: status
    plugin = await _load_engaged_plugin(api)
    try:
        event = _event_for_group("interesting news", message_id="anchor")
        other = _event_for_group("another task", message_id="other")
        batch = ObservedMessageBatch(
            "test:group:g1",
            time.perf_counter(),
            [other.payload.message, event.payload.message],
        )
        assert plugin._remove_handled(batch, event.payload.session_id)
        assert batch.messages == [event.payload.message]
        await api.registered_event_handlers[MessageObserved][0](event)
        await _drain_plugin_tasks(plugin)
        assert len(api.agent_response_requests) == 1
        assert "waiting_tools" in api.llm_calls[0]["messages"][1]["content"]
        assert not plugin._proactive_active(event.payload.session_id)
        handler = api.registered_event_handlers[MessageSent][0]
        await handler(MessageSent(payload=other.payload, source="message_router"))
        assert plugin._pending_requests
        await handler(MessageSent(payload=event.payload, source="message_router"))
        assert not plugin._pending_requests
    finally:
        await plugin.on_unload()


async def test_silent_change_keeps_other_speakers_and_later_arrivals():
    api = _JoinerAPI([])
    api.get_session_run_status = lambda _: {
        "active": True,
        "proactive_active": False,
        "updated_message_ids": ["m1"],
    }
    plugin = await _load_engaged_plugin(api)
    try:
        sm = plugin._sm
        now = time.monotonic()
        sm.transition_to_engaged(SESSION_ID, now)
        sm.append_to_batch(
            SESSION_ID, _message("m3", "later"), plugin._config.engagement, now
        )
        state = sm.get_state(SESSION_ID)
        plugin._pending_requests[SESSION_ID] = _PendingRequest(
            requested_at=now,
            session_id=SESSION_ID,
            anchor_id="m1",
            batch=(_message("m1", "wide"), _message("m2", "weather", "bob")),
            batch_started=now - 1,
            episode_id=state.episode_id,
        )
        await plugin._monitor_agent_run(SESSION_ID, SESSION_ID, 0, 0)
        batch = sm.get_batch(SESSION_ID)
        assert [m.message_id for m in batch.messages] == ["m2", "m3"]
        assert batch.started_at == now - 1 and not state.low_value_strikes
        assert not plugin._pending_requests
    finally:
        await plugin.on_unload()


async def test_mixed_control_and_tool_call_cannot_commit_stale_action():
    async with scenario() as case:
        model, _, router, bus, tracker, channel, started, gates, calls = case
        await _publish(bus, msg("alice"))
        await started[0].wait()
        target = tracker.get(SESSION_ID).work
        await observe(bus, _message("wide", "landscape", "alice"))
        attempts = []

        async def chat(*, messages, tools, **kwargs):
            if not attempts:
                attempts.append(1)
                return ProviderResponse(
                    "draft",
                    [choose(target, "wide"), ToolCall("stale", "slow", {"idx": 0})],
                )
            assert any("Work update rejected" in m.content for m in messages)
            return ProviderResponse("clarify")

        model._chat_impl = chat
        gates[0].set()
        await _finish_runs(router)
        assert calls == [("alice", 0)] and not target.revision
        assert [m.text for _, m in channel.sent] == ["clarify"]


def test_acknowledging_an_observation_does_not_commit_a_correction():
    attention, ctx, target = evidence_setup()
    attention.observe(_message("m1", "wide", "alice"), ctx, time.perf_counter())
    attention.handled.mark("m1")
    offered = attention.choices(target)
    assert offered and not attention.handled.ids(applied_only=True)
    assert attention.apply(target, offered, choose(target, "m1").arguments)
    assert attention.handled.ids(applied_only=True) == {"m1"}


async def test_social_attention_is_grounded_visible_and_expires_with_work():
    attention = {
        "focus": {
            "text": "select wallpapers",
            "work_message_id": "m1",
            "evidence_ids": ["m1"],
        },
        "expectation": {"text": "which orientation?", "evidence_ids": ["m1", "m2"]},
        "awareness": {"text": "hot weather", "evidence_ids": ["m2"]},
    }
    api = _JoinerAPI(
        [
            json.dumps(
                {
                    "social": {
                        "attention": attention,
                        "thoughts": [],
                        "task_focused": True,
                    }
                }
            )
        ]
    )
    work = [{"message_id": "m1", "phase": "waiting_tools"}]
    api.get_session_run_status = lambda _: {"group_work": work}
    social = SocialContinuity(api, InnerThoughtsConfig())
    messages = (_message("m1", "wallpapers", "alice"), _message("m2", "weather", "bob"))
    turn = SocialTurn(SESSION_ID, SESSION_ID, "", messages, "m2")
    await social.chat(turn, system="", prompt="", model="cheap")
    snapshot = await social.snapshot(
        SESSION_ID, SESSION_ID, "", visible_message_ids=frozenset({"m1"})
    )
    assert (
        "select wallpapers" in snapshot
        and "weather" not in snapshot
        and "orientation" not in snapshot
    )
    work.clear()
    assert not await social.snapshot(
        SESSION_ID, SESSION_ID, "", visible_message_ids=frozenset({"m1"})
    )
    assert "hot weather" in await social.snapshot(SESSION_ID, SESSION_ID, "")
    state = next(iter(social._states.values()))
    state.prune(time.time() + 601, social.config)
    assert not state.attention.notes()
    assert len(api.llm_calls) == 1
