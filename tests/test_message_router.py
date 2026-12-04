"""Tests for MessageRouter."""

from __future__ import annotations

import asyncio
import pytest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from nahida_bot.agent.loop import LoopEvent
from nahida_bot.agent.memory.models import (
    ConversationTurn,
    MemoryRecord,
    SessionSummary,
)
from nahida_bot.agent.memory.store import MemoryStore
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.channel_registry import ChannelRegistry
from nahida_bot.core.events import (
    AgentResponseRequested,
    AgentResponseRequestPayload,
    AgentRunCancelled,
    AgentRunFinished,
    AgentRunStarted,
    AgentStopPayload,
    AgentStopRequested,
    EventBus,
    EventContext,
    MessageObserved,
    MessageReceived,
    MessagePayload,
    MessageSent,
)
from nahida_bot.core.group_timeline import (
    GroupRunInput,
    TimelineWindow,
    acknowledged_group_turn,
    build_group_timeline,
)
from nahida_bot.core.router import MessageRouter, RouterConfig
from nahida_bot.core.chat_mute import ChatMuteService
from nahida_bot.core.session_runner import SessionRunner
from nahida_bot.core.temp_files import ManagedTempFileService
from nahida_bot.plugins.base import (
    AttentionFrame,
    ChatContext,
    InboundAttachment,
    InboundMessage,
    MessageContext,
    OutboundMessage,
    Plugin,
)
from nahida_bot.plugins.commands import (
    CommandEntry,
    CommandMatcher,
    CommandRegistry,
    CommandResult,
)
from nahida_bot.plugins.manifest import PluginManifest
from nahida_bot.plugins.registry import ToolEntry, ToolRegistry
from nahida_bot.workspace.manager import WorkspaceManager


# ── Helpers ──────────────────────────────────────────────────


def _inbound(text: str = "hello", platform: str = "test") -> InboundMessage:
    from nahida_bot.plugins.base import ChatContext

    return InboundMessage(
        message_id="1",
        platform=platform,
        chat_id="c1",
        user_id="u1",
        text=text,
        raw_event={},
        chat_context=ChatContext(platform=platform, chat_type="private"),
    )


async def test_observed_batch_budget_favors_recent_and_keeps_complete_envelopes() -> (
    None
):
    now = datetime.now(UTC)
    observed = replace(
        _inbound("很长的旁听消息\n" * 1000),
        is_group=True,
        message_id="other-message",
        message_context=MessageContext(
            channel="test",
            chat_type="group",
            chat_id="c1",
            sender_id="other-bot",
            sender_display_name="纳西妲",
            message_id="other-message",
            mentioned_user_ids=("another-user",),
        ),
    )
    anchor = replace(
        _inbound("回复这位群友"),
        message_id="anchor",
        is_group=True,
        chat_context=ChatContext(platform="test", chat_type="group"),
    )
    newest = replace(anchor, message_id="newest", text="The most recent observation")
    timeline = await build_group_timeline(
        [],
        GroupRunInput(
            (anchor,),
            AttentionFrame("proactive_join", "anchor", messages=(observed, newest)),
        ),
        TimelineWindow(now, None, 20, 600, 900, 300, True),
    )
    rendered = timeline.lines[0].text

    assert "sender: 纳西妲(other-bot)" in rendered
    assert "mentions_bot: no" in rendered
    assert "mentioned_user_ids: another-user" in rendered
    assert "[message text truncated]" in rendered
    assert rendered.endswith("</message_context>")
    assert timeline.lines[1].message_id == "newest"
    assert "The most recent observation" in timeline.lines[1].text
    assert len(rendered) + len(timeline.lines[1].text) + 4 <= 600


async def test_milky_quote_follows_acknowledged_message_in_same_second() -> None:
    second = datetime.now(UTC).replace(microsecond=0)
    address = ChatAddress("milky", "group", "c1")
    sent_at = second + timedelta(milliseconds=500)
    visible_reply = acknowledged_group_turn(
        address, "41", OutboundMessage(text="My reply"), sent_at
    )
    trigger = replace(
        _inbound("I am quoting you", platform="milky"),
        is_group=True,
        chat_context=ChatContext(platform="milky", chat_type="group"),
        timestamp=second.timestamp(),
        message_id="42",
        reply_to="41",
    )
    timeline = await build_group_timeline(
        [
            MemoryRecord(
                1,
                address.chat_key,
                replace(visible_reply, role="user", source="group_observation"),
            ),
            MemoryRecord(2, address.chat_key, visible_reply),
        ],
        GroupRunInput((trigger,)),
        TimelineWindow(second + timedelta(seconds=1), None, 20, 4000, 900, 300, True),
    )
    assert [line.message_id for line in timeline.lines] == ["41", "42"]
    assert [line.role for line in timeline.lines] == ["bot_message", "current_request"]


@pytest.mark.parametrize("reset_after_image", [False, True])
async def test_group_timeline_follows_scoped_quote_chain_to_original_image(
    reset_after_image: bool,
) -> None:
    now = datetime.now(UTC)
    group = ChatContext(platform="test", chat_type="group")
    anchor = replace(
        _inbound("I meant the original picture"),
        chat_context=group,
        is_group=True,
        message_id="current",
        reply_to="bot-reply",
        timestamp=now.timestamp(),
    )
    address = ChatAddress("test", "group", "c1")
    old = now - timedelta(minutes=20)
    turns = {
        "bot-reply": acknowledged_group_turn(
            address,
            "bot-reply",
            OutboundMessage("I answered", reply_to="question"),
            old + timedelta(seconds=2),
        ),
        "question": ConversationTurn(
            "user",
            "Did you see it?",
            metadata={"message_id": "question", "reply_to": "picture"},
            created_at=old + timedelta(seconds=1),
        ),
        "picture": ConversationTurn(
            "user",
            "[Image]",
            source="group_observation",
            metadata={
                "message_id": "picture",
                "observed_only": True,
                "reply_to": "out-of-scope",
                "attachments": [{"kind": "image", "description": "a red balloon"}],
            },
            created_at=old,
        ),
    }
    find_turn = AsyncMock(
        side_effect=lambda message_id: MemoryRecord(
            1, address.chat_key, turns[message_id]
        )
    )
    window = TimelineWindow(
        now,
        old + timedelta(microseconds=1) if reset_after_image else None,
        20,
        4000,
        900,
        300,
        False,
    )
    timeline = await build_group_timeline(
        [], GroupRunInput((anchor,)), window, find_turn=find_turn
    )
    assert [call.args[0] for call in find_turn.await_args_list] == [
        "bot-reply",
        "question",
        "picture",
    ]
    expected = ["question", "bot-reply", "current"]
    if not reset_after_image:
        expected.insert(0, "picture")
        assert "a red balloon" in timeline.lines[0].text
        assert timeline.lines[0].quote_depth == 3
    assert [line.message_id for line in timeline.lines] == expected


class _StubChannel(Plugin):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._channel_id = self.manifest.id
        self.reply_to_inbound: bool | None = None
        self.sent: list[tuple[str, OutboundMessage]] = []

    @property
    def channel_id(self) -> str:
        return self._channel_id

    async def on_load(self) -> None:
        pass

    async def handle_inbound_event(self, event: dict[str, Any]) -> None:
        pass

    async def send_message(self, target: str, message: OutboundMessage) -> str:
        self.sent.append((target, message))
        return "msg_1"


class _MockMemoryStore(MemoryStore):
    """Minimal MemoryStore mock."""

    def __init__(self) -> None:
        self.sessions: dict[str, list[ConversationTurn]] = {}
        self.workspace_ids: dict[str, str | None] = {}
        self.persisted_overrides: dict[str, str] = {}
        self.session_meta: dict[str, dict[str, Any]] = {}
        self.get_recent_calls = 0

    async def ensure_session(
        self, session_id: str, workspace_id: str | None = None
    ) -> None:
        self.sessions.setdefault(session_id, [])
        self.workspace_ids[session_id] = workspace_id

    async def append_turn(self, session_id: str, turn: ConversationTurn) -> int:
        self.sessions.setdefault(session_id, []).append(turn)
        return len(self.sessions[session_id])

    async def get_recent(
        self, session_id: str, *, limit: int = 50
    ) -> list[MemoryRecord]:
        self.get_recent_calls += 1
        turns = self.sessions.get(session_id, [])
        return [
            MemoryRecord(turn_id=i, session_id=session_id, turn=t)
            for i, t in enumerate(turns[-limit:])
        ]

    async def search(
        self, session_id: str, query: str, *, limit: int = 10
    ) -> list[MemoryRecord]:
        return []

    async def evict_before(self, cutoff: datetime) -> int:
        return 0

    async def clear_session(self, session_id: str) -> int:
        turns = self.sessions.pop(session_id, [])
        self.workspace_ids.pop(session_id, None)
        self.session_meta.pop(session_id, None)
        return len(turns)

    async def list_sessions(self, *, limit: int = 50) -> list[SessionSummary]:
        now = datetime.now(UTC).isoformat()
        summaries = [
            SessionSummary(
                session_id=session_id,
                workspace_id=self.workspace_ids.get(session_id),
                created_at=now,
                last_active_at=now,
                turn_count=len(turns),
                metadata=dict(self.session_meta.get(session_id, {})),
            )
            for session_id, turns in self.sessions.items()
        ]
        return summaries[:limit]

    async def persist_active_session(self, chat_key: str, session_id: str) -> None:
        self.persisted_overrides[chat_key] = session_id

    async def load_active_sessions(self) -> dict[str, str]:
        return dict(self.persisted_overrides)

    async def get_session_meta(self, session_id: str) -> dict[str, Any]:
        return dict(self.session_meta.get(session_id, {}))

    async def update_session_meta(
        self, session_id: str, updates: dict[str, Any]
    ) -> None:
        self.session_meta.setdefault(session_id, {}).update(updates)


class _MockAgentLoop:
    """Minimal AgentLoop mock."""

    def __init__(self, response: str = "agent reply") -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def run(self, **kwargs: Any) -> Any:
        return await _collect_run_result(self.run_stream(**kwargs))

    async def run_stream(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        yield LoopEvent(type="text", text=self.response)
        yield LoopEvent(type="done", final_response=self.response)


async def _collect_run_result(stream: Any) -> Any:
    """Consume an async generator of LoopEvents and return a mock AgentRunResult."""
    async for event in stream:
        if event.type == "done":
            result = MagicMock()
            result.final_response = event.final_response or ""
            result.assistant_messages = event.assistant_messages or []
            result.tool_messages = event.tool_messages or []
            result.steps = event.steps
            result.trace_id = event.trace_id
            result.error = event.error
            return result
    result = MagicMock()
    result.final_response = ""
    return result


def _make_router(
    *,
    agent: Any = None,
    memory: Any = None,
    tool_registry: ToolRegistry | None = None,
    workspace_manager: WorkspaceManager | None = None,
    config: RouterConfig | None = None,
    temp_file_service: ManagedTempFileService | None = None,
    mute_service: ChatMuteService | None = None,
) -> tuple[MessageRouter, EventBus, ChannelRegistry, CommandRegistry]:
    event_bus = EventBus(EventContext(app=None, settings=None, logger=MagicMock()))  # type: ignore[arg-type]
    command_registry = CommandRegistry()
    command_matcher = CommandMatcher()
    channel_registry = ChannelRegistry()

    # Register a stub channel for the "test" platform
    manifest = PluginManifest(id="test", name="Test", version="1.0", entrypoint="t:T")
    channel = _StubChannel(api=MagicMock(), manifest=manifest)
    channel_registry.register(channel)

    runner = SessionRunner(
        agent_loop=agent,
        memory_store=memory,
        tool_registry=tool_registry,
        workspace_manager=workspace_manager,
    )

    router = MessageRouter(
        event_bus=event_bus,
        command_registry=command_registry,
        command_matcher=command_matcher,
        channel_registry=channel_registry,
        runner=runner,
        workspace_manager=workspace_manager,
        config=config,
        temp_file_service=temp_file_service,
        mute_service=mute_service,
    )
    return router, event_bus, channel_registry, command_registry


# ── Tests ────────────────────────────────────────────────────


@pytest.fixture
async def chat_mute_router(tmp_path):
    from nahida_bot.core.config import MuteConfig
    from nahida_bot.db.engine import DatabaseEngine
    from nahida_bot.db.repositories.sqlite_chat_mute_repo import (
        SQLiteChatMuteRepository,
    )
    from nahida_bot.identity.authorization import AuthorizationGate
    from nahida_bot.plugins.builtin.commands import BuiltinCommandsPlugin

    engine = DatabaseEngine(tmp_path / "mute.db")
    await engine.initialize()
    clock = [1000.0]
    service = ChatMuteService(
        SQLiteChatMuteRepository(engine),
        MuteConfig(enabled=True),
        AuthorizationGate(frozenset({"test:user:u1"})),
        clock=lambda: clock[0],
    )
    memory, agent = _MockMemoryStore(), _MockAgentLoop()
    router, bus, channels, commands = _make_router(
        agent=agent,
        memory=memory,
        mute_service=service,
    )
    api = MagicMock()
    api.message_router = router

    def register(name, handler, **kwargs):
        commands.register(
            CommandEntry(
                name=name,
                handler=handler,
                description=kwargs.get("description", ""),
                aliases=tuple(kwargs.get("aliases", ())),
                plugin_id="builtin-commands",
            )
        )

    api.register_command = register
    plugin = BuiltinCommandsPlugin(
        api=api,
        manifest=PluginManifest(
            id="builtin-commands", name="Builtin", version="1", entrypoint="x:X"
        ),
    )
    plugin._register_commands()
    await router.start()
    try:
        yield router, bus, channels.get("test"), memory, agent, service, clock
    finally:
        await router.stop(mode="abort")
        await engine.close()


async def _publish_mute_input(bus, text, *, group=False, user="u1"):
    inbound = replace(
        _inbound(text),
        user_id=user,
        message_id=text,
        chat_context=ChatContext(
            platform="test", chat_type="group" if group else "private"
        ),
        mentions_bot=not text.startswith("/"),
        is_group=group,
    )
    await bus.publish(
        MessageReceived(
            payload=MessagePayload(message=inbound, session_id=""), source="test"
        )
    )
    return inbound


async def _wait_mute_router_idle(router):
    async with asyncio.timeout(2):
        while router.active_agent_run_count:
            await asyncio.sleep(0)


class TestChatMuteRouter:
    @pytest.mark.parametrize("group", [False, True])
    async def test_mentions_are_observed_commands_remain_available(
        self, chat_mute_router, group
    ):
        router, bus, channel, memory, agent, _, _ = chat_mute_router
        await _publish_mute_input(bus, "/虚空下线控制 30m", group=group)
        await _publish_mute_input(bus, "@bot please reply", group=group)
        await _publish_mute_input(bus, "/mute status", group=group, user="other")
        assert not agent.calls
        session_id = f"test:{'group' if group else 'private'}:c1"
        turns = [turn for turn in memory.sessions[session_id] if turn.role == "user"]
        assert len(turns) == 1 and turns[0].metadata["observed_only"]
        assert len(channel.sent) == 2
        assert channel.sent[0][1].text.startswith("[Command] /mute\n")
        assert "Chat muted." in channel.sent[0][1].text
        assert "30m" in channel.sent[1][1].text
        await _publish_mute_input(bus, "/unmute", group=group)
        await _publish_mute_input(bus, "reply now", group=group)
        await _wait_mute_router_idle(router)
        assert len(agent.calls) == 1
        assert "Chat unmuted." in channel.sent[2][1].text
        # The muted input remains nearby context on private and group chats.
        call = agent.calls[0]
        if group:
            assert "please reply" in call["user_message"]
        else:
            assert any("please reply" in m.content for m in call["history_messages"])

    async def test_new_session_does_not_bypass_mute(self, chat_mute_router):
        router, bus, _, memory, agent, _, _ = chat_mute_router
        await _publish_mute_input(bus, "/mute")
        address = ChatAddress(channel="test", target_type="private", target_id="c1")
        router.set_active_session(address, "test:private:c1:fresh")
        await _publish_mute_input(bus, "still muted")
        assert not agent.calls
        assert memory.sessions["test:private:c1:fresh"][0].metadata["observed_only"]

    async def test_expiry_notice_once_and_reply_restored(self, chat_mute_router):
        router, bus, channel, _, agent, _, clock = chat_mute_router
        await _publish_mute_input(bus, "/mute 1s")
        clock[0] += 1
        await _publish_mute_input(bus, "expired")
        await _wait_mute_router_idle(router)
        await _publish_mute_input(bus, "next")
        await _wait_mute_router_idle(router)
        assert len(agent.calls) == 2
        assert (
            sum("Chat unmuted." in outbound.text for _, outbound in channel.sent) == 1
        )

    async def test_non_admin_cannot_change_state(self, chat_mute_router):
        _, bus, channel, _, _, service, _ = chat_mute_router
        await _publish_mute_input(bus, "/mute", user="other")
        address = ChatAddress(channel="test", target_type="private", target_id="c1")
        assert not (await service.status(address)).muted
        assert "authorization.admins" in channel.sent[0][1].text

    async def test_untriggered_expiry_and_proactive_join(self, chat_mute_router):
        router, bus, channel, memory, agent, _, clock = chat_mute_router
        await _publish_mute_input(bus, "/mute 1s", group=True)
        inbound = replace(
            _inbound("ambient"),
            chat_context=ChatContext(platform="test", chat_type="group"),
            is_group=True,
        )
        router._config.group_context_enabled = False
        await bus.publish(
            MessageObserved(
                payload=MessagePayload(message=inbound, session_id=""), source="test"
            )
        )
        turns = memory.sessions["test:group:c1"]
        assert [turn.content for turn in turns if turn.role == "user"] == ["ambient"]
        address = ChatAddress(channel="test", target_type="group", target_id="c1")
        request = AgentResponseRequested(
            payload=AgentResponseRequestPayload(
                message=inbound,
                session_id="test:group:c1",
                chat_address=address,
                requester_plugin_id="joiner",
                reason="join the conversation",
            ),
            source="joiner",
        )
        result = await bus.publish(request)
        assert result.failures and "muted:" in result.failures[0].error
        assert not agent.calls
        assert [turn.content for turn in turns if turn.role == "user"] == ["ambient"]
        clock[0] += 1
        await bus.publish(
            MessageObserved(
                payload=MessagePayload(message=inbound, session_id=""), source="test"
            )
        )
        assert "Chat unmuted." in channel.sent[-1][1].text

    async def test_inflight_reply_and_all_pending_inputs_are_suppressed(
        self, chat_mute_router
    ):
        from nahida_bot.core.router import PendingMessage
        from collections import deque

        router, bus, channel, memory, agent, _, _ = chat_mute_router
        stop_event = asyncio.Event()
        waiting = asyncio.create_task(stop_event.wait())
        router._runner.run_tracker.start("test:private:c1", waiting, stop_event)
        router._pending["test:private:c1"] = deque(
            [
                PendingMessage(inbound=_inbound("queued one"), workspace_id=None),
                PendingMessage(inbound=_inbound("queued two"), workspace_id=None),
            ]
        )
        try:
            await _publish_mute_input(bus, "/mute")
            assert stop_event.is_set()
            await router._send_response(_inbound(), "test:private:c1", "late reply")
            assert len(channel.sent) == 1
            router._runner.run_tracker.finish("test:private:c1")
            await router._drain_pending("test:private:c1")
            assert not router._pending and not agent.calls
            assert len(memory.sessions["test:private:c1"]) == 2
        finally:
            stop_event.set()
            await waiting


class TestMessageRouterSessionId:
    def test_session_id_format(self) -> None:
        address = ChatAddress(
            channel="telegram", target_type="private", target_id="123"
        )
        assert MessageRouter.make_session_id(address) == "telegram:private:123"

    def test_session_id_deterministic(self) -> None:
        address = ChatAddress(channel="qq", target_type="group", target_id="456")
        a = MessageRouter.make_session_id(address)
        b = MessageRouter.make_session_id(address)
        assert a == b

    def test_legacy_active_session_id_falls_back_to_legacy_override(self) -> None:
        router, _, _, _ = _make_router()
        router._active_sessions["telegram:123"] = "telegram:123:override"

        assert (
            router.get_active_session_id(
                ChatAddress(channel="telegram", target_type="unknown", target_id="123")
            )
            == "telegram:123:override"
        )

    def test_typed_active_session_id_uses_typed_override(self) -> None:
        router, _, _, _ = _make_router()
        address = ChatAddress(
            channel="telegram", target_type="private", target_id="123"
        )
        router._active_sessions[str(address)] = f"{address}:abc12345"

        assert router.get_active_session_id(address) == "telegram:private:123:abc12345"
        assert (
            router.get_active_session_id(
                ChatAddress(channel="telegram", target_type="unknown", target_id="123")
            )
            == "telegram:123"
        )


class TestMessageRouterCommandDispatch:
    async def test_command_match_dispatches_to_handler(self) -> None:
        router, event_bus, channel_registry, command_registry = _make_router()

        handler_response = "pong!"
        handler = AsyncMock(return_value=handler_response)
        command_registry.register(
            CommandEntry(
                name="ping",
                handler=handler,
                description="Ping",
                aliases=(),
                plugin_id="p1",
            )
        )

        await router.start()
        inbound = _inbound("/ping")
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=inbound,
                    session_id="test:private:c1",
                ),
                source="test",
            )
        )
        await router.stop()

        handler.assert_awaited_once()
        assert handler.call_args.kwargs["args"] == ""
        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        assert channel.sent[0][1].reply_to == "1"

    async def test_command_with_args(self) -> None:
        router, event_bus, _, command_registry = _make_router()

        handler = AsyncMock(return_value="ok")
        command_registry.register(
            CommandEntry(
                name="echo",
                handler=handler,
                description="Echo",
                aliases=(),
                plugin_id="p1",
            )
        )

        await router.start()
        inbound = _inbound("/echo hello world")
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=inbound, session_id="test:private:c1"),
                source="test",
            )
        )
        await router.stop()

        handler.assert_awaited_once()
        assert handler.call_args.kwargs["args"] == "hello world"

    async def test_command_reply_to_can_be_disabled_globally(self) -> None:
        router, event_bus, channel_registry, command_registry = _make_router(
            config=RouterConfig(reply_to_inbound=False)
        )
        handler = AsyncMock(return_value="ok")
        command_registry.register(
            CommandEntry(
                name="ping",
                handler=handler,
                description="Ping",
                aliases=(),
                plugin_id="p1",
            )
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("/ping"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        assert channel.sent[0][1].reply_to == ""

    async def test_channel_reply_to_override_can_disable_global_default(self) -> None:
        router, event_bus, channel_registry, command_registry = _make_router(
            config=RouterConfig(reply_to_inbound=True)
        )
        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        channel.reply_to_inbound = False
        handler = AsyncMock(return_value="ok")
        command_registry.register(
            CommandEntry(
                name="ping",
                handler=handler,
                description="Ping",
                aliases=(),
                plugin_id="p1",
            )
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("/ping"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        assert channel.sent[0][1].reply_to == ""

    async def test_channel_reply_to_override_can_enable_global_disabled(self) -> None:
        router, event_bus, channel_registry, command_registry = _make_router(
            config=RouterConfig(reply_to_inbound=False)
        )
        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        channel.reply_to_inbound = True
        handler = AsyncMock(return_value="ok")
        command_registry.register(
            CommandEntry(
                name="ping",
                handler=handler,
                description="Ping",
                aliases=(),
                plugin_id="p1",
            )
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("/ping"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        assert channel.sent[0][1].reply_to == "1"

    async def test_command_can_return_outbound_message(self) -> None:
        router, event_bus, channel_registry, command_registry = _make_router()
        outbound = OutboundMessage(text="file attached", attachments=[])
        handler = AsyncMock(return_value=outbound)
        command_registry.register(
            CommandEntry(
                name="report",
                handler=handler,
                description="Report",
                aliases=(),
                plugin_id="p1",
            )
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("/report"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        sent = channel.sent[0][1]
        assert sent.text == "[Command] /report\n\nfile attached"
        assert sent.attachments == outbound.attachments
        assert sent.extra == outbound.extra
        assert sent.reply_to == outbound.reply_to
        assert outbound.text == "file attached"

    async def test_command_returned_managed_temp_attachment_is_cleaned(
        self, tmp_path: Path
    ) -> None:
        temp_file_service = ManagedTempFileService(tmp_path / "plugin_temp")
        temp_file = await temp_file_service.create_temp_file(
            plugin_id="p1",
            suffix=".png",
            purpose="test-command",
        )
        temp_path = Path(temp_file.path)
        temp_path.write_bytes(b"png")
        meta_path = temp_path.with_name(f"{temp_path.name}.meta.json")
        router, event_bus, channel_registry, command_registry = _make_router(
            temp_file_service=temp_file_service
        )
        handler = AsyncMock(
            return_value=CommandResult.outbound(
                OutboundMessage(
                    text="file attached",
                    attachments=[
                        temp_file.as_attachment(type="photo", mime_type="image/png")
                    ],
                )
            )
        )
        command_registry.register(
            CommandEntry(
                name="report",
                handler=handler,
                description="Report",
                aliases=(),
                plugin_id="p1",
            )
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("/report"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        assert len(channel.sent[0][1].attachments) == 1
        assert not temp_path.exists()
        assert not meta_path.exists()

    async def test_onebot_outbound_includes_typed_chat_address(self) -> None:
        from nahida_bot.plugins.base import ChatContext

        router, event_bus, channel_registry, command_registry = _make_router()
        manifest = PluginManifest(
            id="onebot",
            name="OneBot",
            version="1.0",
            entrypoint="t:T",
        )
        onebot_channel = _StubChannel(api=MagicMock(), manifest=manifest)
        channel_registry.register(onebot_channel)
        handler = AsyncMock(return_value="ok")
        command_registry.register(
            CommandEntry(
                name="ping",
                handler=handler,
                description="Ping",
                aliases=(),
                plugin_id="p1",
            )
        )
        inbound = InboundMessage(
            message_id="1",
            platform="onebot",
            chat_id="20001",
            user_id="10001",
            text="/ping",
            raw_event={},
            is_group=True,
            chat_context=ChatContext(platform="onebot", chat_type="group"),
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=inbound, session_id=""),
                source="onebot",
            )
        )
        await router.stop()

        assert onebot_channel.sent[0][0] == "20001"
        assert onebot_channel.sent[0][1].extra["chat_address"] == ("onebot:group:20001")

    async def test_command_can_suppress_response(self) -> None:
        router, event_bus, channel_registry, command_registry = _make_router()
        handler = AsyncMock(return_value=CommandResult.none())
        command_registry.register(
            CommandEntry(
                name="silent",
                handler=handler,
                description="Silent",
                aliases=(),
                plugin_id="p1",
            )
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("/silent"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        assert channel.sent == []

    async def test_command_timeout_returns_timeout_message(self) -> None:
        router, event_bus, channel_registry, command_registry = _make_router(
            config=RouterConfig(
                command_timeout_seconds=0.01,
                command_timeout_message="too slow",
            )
        )

        async def _slow(**kwargs: object) -> str:
            await asyncio.sleep(1)
            return "done"

        command_registry.register(
            CommandEntry(
                name="slow",
                handler=_slow,
                description="Slow",
                aliases=(),
                plugin_id="p1",
            )
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("/slow"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        assert channel.sent[0][1].text == "[Command] /slow\n\ntoo slow"


class TestMessageRouterAgentDispatch:
    async def test_no_command_dispatches_to_agent(self) -> None:
        agent = _MockAgentLoop(response="agent says hi")
        router, event_bus, _, _ = _make_router(agent=agent)

        await router.start()
        inbound = _inbound("what is 2+2?")
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=inbound, session_id="test:private:c1"),
                source="test",
            )
        )
        await router.stop()

        assert len(agent.calls) == 1
        visible_user_message = agent.calls[0]["user_message"]
        assert visible_user_message.startswith(
            '<message_context trust="untrusted" role="user">\n'
        )
        assert "channel: test/private:c1" in visible_user_message
        assert "sender: u1" in visible_user_message
        assert "text:\n  what is 2+2?" in visible_user_message

    async def test_node_input_uses_requested_session_and_source_tag(self) -> None:
        agent = _MockAgentLoop(response="node reply")
        memory = _MockMemoryStore()
        router, event_bus, channels, _ = _make_router(agent=agent, memory=memory)
        router.set_active_session(
            ChatAddress(channel="test", target_type="private", target_id="c1"),
            "test:private:c1:active",
        )
        sent_events: list[MessageSent] = []

        async def capture_sent(event: MessageSent, ctx: EventContext) -> None:
            sent_events.append(event)

        event_bus.subscribe(MessageSent, capture_sent)
        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=_inbound("from desktop"),
                    session_id="test:private:c1:desktop",
                ),
                source="node:desktop-1",
            )
        )
        await router.stop()

        assert agent.calls[0]["session_id"] == "test:private:c1:desktop"
        assert memory.sessions["test:private:c1:desktop"][0].source == "node"
        assert sent_events[0].payload.outbound is not None
        assert sent_events[0].payload.outbound.text == "node reply"
        channel = channels.get("test")
        assert isinstance(channel, _StubChannel)
        assert channel.sent[0][1].reply_to == ""

    async def test_agent_response_requested_dispatches_proactive_join(self) -> None:
        from nahida_bot.plugins.base import ChatContext

        memory = _MockMemoryStore()
        agent = _MockAgentLoop(response="joining")
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)
        inbound = InboundMessage(
            message_id="m1",
            platform="test",
            chat_id="g1",
            user_id="u1",
            text="we are discussing deployments",
            raw_event={},
            is_group=True,
            chat_context=ChatContext(platform="test", chat_type="group"),
        )

        await router.start()
        await event_bus.publish(
            AgentResponseRequested(
                payload=AgentResponseRequestPayload(
                    message=inbound,
                    session_id="test:group:g1",
                    chat_address=ChatAddress(
                        channel="test",
                        target_type="group",
                        target_id="g1",
                    ),
                    requester_plugin_id="conversation_joiner",
                    reason="useful context",
                    instruction="focus on deployment status",
                ),
                source="conversation_joiner",
            )
        )
        await router.stop()

        assert len(agent.calls) == 1
        assert "Proactive Conversation Join" in agent.calls[0]["system_prompt"]
        assert "focus on deployment status" not in agent.calls[0]["system_prompt"]
        assert any(
            m.source == "proactive_intent" and "focus on deployment status" in m.content
            for m in agent.calls[0]["history_messages"]
        )
        turns = memory.sessions["test:group:g1"]
        assert [turn.source for turn in turns if turn.role == "user"] == [
            "proactive_join"
        ]

    async def test_agent_response_requested_batch_context_and_reply_anchor(
        self,
    ) -> None:
        from nahida_bot.plugins.base import ChatContext, SenderContext

        agent = _MockAgentLoop(response="agent reply")
        memory = _MockMemoryStore()
        router, event_bus, channel_registry, _ = _make_router(
            agent=agent,
            memory=memory,
            config=RouterConfig(reply_to_inbound=True),
        )
        inbound = InboundMessage(
            message_id="m2",
            platform="test",
            chat_id="g1",
            user_id="u2",
            text="but will it spam?",
            raw_event={},
            is_group=True,
            chat_context=ChatContext(platform="test", chat_type="group"),
            sender_context=SenderContext(display_name="Bob", platform_user_id="u2"),
        )
        batch = (
            InboundMessage(
                message_id="m1",
                platform="test",
                chat_id="g1",
                user_id="u1",
                text="should we enable this?",
                raw_event={},
                is_group=True,
                chat_context=ChatContext(platform="test", chat_type="group"),
                sender_context=SenderContext(
                    display_name="Alice",
                    platform_user_id="u1",
                ),
            ),
            inbound,
            InboundMessage(
                message_id="m3",
                platform="test",
                chat_id="g1",
                user_id="u3",
                text="cooldown may handle it",
                raw_event={},
                is_group=True,
                chat_context=ChatContext(platform="test", chat_type="group"),
                sender_context=SenderContext(
                    display_name="Carol",
                    platform_user_id="u3",
                ),
            ),
        )

        await router.start()
        # Real channel flow persists every untriggered batch message as
        # observed-only before ConversationJoiner asks for a proactive run.
        for observed_message in batch:
            await event_bus.publish(
                MessageObserved(
                    payload=MessagePayload(
                        message=observed_message,
                        session_id="test:group:g1",
                    ),
                    source="test",
                )
            )
        await event_bus.publish(
            AgentResponseRequested(
                payload=AgentResponseRequestPayload(
                    message=inbound,
                    session_id="test:group:g1",
                    chat_address=ChatAddress(
                        channel="test",
                        target_type="group",
                        target_id="g1",
                    ),
                    requester_plugin_id="conversation_joiner",
                    reason="batch",
                    instruction="focus on the spam concern",
                    observed_messages=batch,
                    reply_to_message_id="m2",
                    attention_frame=AttentionFrame(
                        trigger_kind="engaged_continue",
                        episode_id="episode-1",
                        anchor_message_id="m2",
                        messages=batch,
                        reason="batch",
                        focus="spam concern",
                        reply_to_message_id="m2",
                        max_chars=2000,
                    ),
                ),
                source="conversation_joiner",
            )
        )
        await router.stop()

        system_prompt = agent.calls[0]["system_prompt"]
        user_message = agent.calls[0]["user_message"]
        assert "Group Chat Timeline" in system_prompt
        assert 'delivery quotes message_id "m2"' in user_message
        assert user_message.count("but will it spam?") == 1
        assert user_message.index("message_id: m1") < user_message.index(
            "message_id: m2"
        )
        assert user_message.index("message_id: m2") < user_message.index(
            "message_id: m3"
        )
        assert 'role="focus_message"' in user_message
        assert 'role="current_request"' not in user_message
        assert "sender: Bob(u2)" in user_message

        turns = memory.sessions["test:group:g1"]
        proactive_turns = [turn for turn in turns if turn.source == "proactive_join"]
        assert len(proactive_turns) == 1
        assert proactive_turns[0].content == "but will it spam?"
        assert proactive_turns[0].metadata is not None
        assert proactive_turns[0].metadata["attention_episode_id"] == "episode-1"
        assert "Conversation Joiner Batch Context" not in proactive_turns[0].content

        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        assert channel.sent[0][1].reply_to == "m2"

    async def test_agent_response_requested_batch_can_disable_reply_anchor(
        self,
    ) -> None:
        from nahida_bot.plugins.base import ChatContext

        agent = _MockAgentLoop(response="agent reply")
        router, event_bus, channel_registry, _ = _make_router(
            agent=agent,
            config=RouterConfig(reply_to_inbound=True),
        )
        inbound = InboundMessage(
            message_id="m2",
            platform="test",
            chat_id="g1",
            user_id="u2",
            text="ambient topic",
            raw_event={},
            is_group=True,
            chat_context=ChatContext(platform="test", chat_type="group"),
        )

        await router.start()
        await event_bus.publish(
            AgentResponseRequested(
                payload=AgentResponseRequestPayload(
                    message=inbound,
                    session_id="test:group:g1",
                    chat_address=ChatAddress(
                        channel="test",
                        target_type="group",
                        target_id="g1",
                    ),
                    requester_plugin_id="conversation_joiner",
                    reason="batch",
                    observed_messages=(inbound,),
                    reply_to_message_id="",
                ),
                source="conversation_joiner",
            )
        )
        await router.stop()

        prompt = agent.calls[0]["user_message"]
        assert "delivery is a group comment without a quote" in prompt
        assert "message_id: m2" in prompt
        assert prompt.count("ambient topic") == 1

        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        assert channel.sent[0][1].reply_to == ""

    async def test_agent_response_requested_active_run_reports_failure(self) -> None:
        from nahida_bot.plugins.base import ChatContext

        agent = _MockAgentLoop(response="agent reply")
        router, event_bus, _, _ = _make_router(agent=agent)
        inbound = InboundMessage(
            message_id="m1",
            platform="test",
            chat_id="g1",
            user_id="u1",
            text="topic",
            raw_event={},
            is_group=True,
            chat_context=ChatContext(platform="test", chat_type="group"),
        )

        await router.start()
        task = asyncio.create_task(asyncio.sleep(60))
        runner = cast(Any, router)._runner
        runner.run_tracker.start("test:group:g1", task, asyncio.Event())
        try:
            result = await event_bus.publish(
                AgentResponseRequested(
                    payload=AgentResponseRequestPayload(
                        message=inbound,
                        session_id="test:group:g1",
                        chat_address=ChatAddress(
                            channel="test",
                            target_type="group",
                            target_id="g1",
                        ),
                        requester_plugin_id="conversation_joiner",
                        reason="batch",
                    ),
                    source="conversation_joiner",
                )
            )
        finally:
            runner.run_tracker.finish("test:group:g1")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await router.stop()

        assert result.failures
        assert "active_run:test:group:g1" in result.failures[0].error
        assert agent.calls == []

    async def test_agent_response_requested_rejects_private_target(self) -> None:
        agent = _MockAgentLoop(response="should not run")
        router, event_bus, _, _ = _make_router(agent=agent)
        inbound = _inbound("hello")

        await router.start()
        await event_bus.publish(
            AgentResponseRequested(
                payload=AgentResponseRequestPayload(
                    message=inbound,
                    session_id="test:private:c1",
                    chat_address=ChatAddress(
                        channel="test",
                        target_type="private",
                        target_id="c1",
                    ),
                    requester_plugin_id="conversation_joiner",
                    reason="not allowed",
                ),
                source="conversation_joiner",
            )
        )
        await router.stop()

        assert agent.calls == []

    async def test_no_agent_no_crash(self) -> None:
        router, event_bus, _, _ = _make_router(agent=None)

        await router.start()
        inbound = _inbound("hello")
        # Should not raise
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=inbound, session_id="test:private:c1"),
                source="test",
            )
        )
        await router.stop()

    async def test_runtime_reasoning_display_override(self) -> None:
        class _ReasoningAgent(_MockAgentLoop):
            async def run_stream(self, **kwargs: Any) -> Any:
                self.calls.append(kwargs)
                yield LoopEvent(type="text", text="answer", reasoning="hidden steps")
                yield LoopEvent(
                    type="done",
                    final_response="answer",
                    reasoning="hidden steps",
                )

        memory = _MockMemoryStore()
        memory.session_meta["test:private:c1"] = {
            "runtime": {"reasoning": {"show": True}}
        }
        agent = _ReasoningAgent(response="answer")
        router, event_bus, channel_registry, _ = _make_router(
            agent=agent,
            memory=memory,
            config=RouterConfig(show_reasoning=False),
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=_inbound("show reasoning"),
                    session_id="",
                ),
                source="test",
            )
        )
        await router.stop()

        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        assert channel.sent[0][1].reasoning == "hidden steps"

    async def test_registered_tools_are_passed_to_agent(self) -> None:
        async def _tool_handler(query: str) -> str:
            return f"result: {query}"

        registry = ToolRegistry()
        registry.register(
            ToolEntry(
                name="search",
                description="Search memory",
                parameters={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
                handler=_tool_handler,
                plugin_id="tool-plugin",
            )
        )
        agent = _MockAgentLoop(response="agent says hi")
        router, event_bus, _, _ = _make_router(agent=agent, tool_registry=registry)

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("use search"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        tools = agent.calls[0]["tools"]
        assert len(tools) == 1
        assert tools[0].name == "search"
        assert tools[0].parameters["required"] == ["query"]

    async def test_active_workspace_root_is_passed_to_agent(
        self, tmp_path: Path
    ) -> None:
        manager = WorkspaceManager(tmp_path)
        manager.initialize()
        agent = _MockAgentLoop(response="agent says hi")
        router, event_bus, _, _ = _make_router(
            agent=agent,
            workspace_manager=manager,
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=_inbound("read workspace"), session_id=""
                ),
                source="test",
            )
        )
        await router.stop()

        assert agent.calls[0]["workspace_root"] == manager.workspace_path("default")


class TestMessageRouterAgentStop:
    """AgentStopRequested event + /new cancellation of in-flight runs."""

    async def test_agent_stop_requested_sets_stop_event(self) -> None:
        """Publishing AgentStopRequested signals the active run's stop_event."""
        router, event_bus, _, _ = _make_router()
        await router.start()
        runner = cast(Any, router)._runner
        stop_event = asyncio.Event()
        task = asyncio.create_task(asyncio.sleep(60))
        runner.run_tracker.start("test:private:c1", task, stop_event)
        try:
            assert not stop_event.is_set()
            await event_bus.publish(
                AgentStopRequested(
                    payload=AgentStopPayload(session_id="test:private:c1"),
                    source="test",
                )
            )
            assert stop_event.is_set()
            # Unknown session is a no-op (request_stop returns False), no error.
            result = await event_bus.publish(
                AgentStopRequested(
                    payload=AgentStopPayload(session_id="test:private:other"),
                    source="test",
                )
            )
            assert not result.failures
        finally:
            runner.run_tracker.finish("test:private:c1")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await router.stop()

    async def test_set_active_session_cancels_inflight_old_run(self) -> None:
        """/new switching session stops a run still in flight on the old one."""
        router, _, _, _ = _make_router()
        await router.start()
        runner = cast(Any, router)._runner
        address = ChatAddress(channel="test", target_type="private", target_id="c1")
        key = address.chat_key
        # The chat's current active session is "old" (e.g. from a prior /new),
        # and a run is in flight on it.
        cast(Any, router)._active_sessions[key] = "test:private:old"
        old_stop = asyncio.Event()
        old_task = asyncio.create_task(asyncio.sleep(60))
        runner.run_tracker.start("test:private:old", old_task, old_stop)
        try:
            assert not old_stop.is_set()
            router.set_active_session(address, "test:private:new")
            # Old session's run was signalled to stop, and the override moved.
            assert old_stop.is_set()
            assert cast(Any, router)._active_sessions[key] == "test:private:new"
        finally:
            runner.run_tracker.finish("test:private:old")
            old_task.cancel()
            await asyncio.gather(old_task, return_exceptions=True)
            await router.stop()

    async def test_set_active_session_does_not_cancel_when_no_active_run(self) -> None:
        """Switching to a new session is a no-op when nothing is running."""
        router, _, _, _ = _make_router()
        await router.start()
        # No run started; this must not raise or request any stop.
        router.set_active_session(
            ChatAddress(channel="test", target_type="private", target_id="c1"),
            "test:private:new",
        )
        await router.stop()

    async def test_stop_abort_requests_stop_then_cancels_straggler(self) -> None:
        """Abort shutdown signals stop_event, then cancels a task that ignores it."""
        router, _, _, _ = _make_router()
        await router.start()
        runner = cast(Any, router)._runner
        stop_event = asyncio.Event()
        task = asyncio.create_task(asyncio.sleep(60))
        runner.run_tracker.start("test:private:c1", task, stop_event)

        try:
            await router.stop(mode="abort", abort_timeout_seconds=0.01)

            assert stop_event.is_set()
            assert task.cancelled()
        finally:
            runner.run_tracker.finish("test:private:c1")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_stop_drain_can_be_promoted_to_abort_by_abort_event(self) -> None:
        """Second Ctrl+C can promote shutdown drain into graceful run abort."""
        router, _, _, _ = _make_router()
        await router.start()
        runner = cast(Any, router)._runner
        stop_event = asyncio.Event()

        async def _worker() -> None:
            await stop_event.wait()

        task = asyncio.create_task(_worker())
        runner.run_tracker.start("test:private:c1", task, stop_event)
        abort_event = asyncio.Event()
        stop_task = asyncio.create_task(
            router.stop(
                mode="drain",
                abort_event=abort_event,
                abort_timeout_seconds=1.0,
            )
        )

        try:
            await asyncio.sleep(0)
            assert not stop_task.done()

            abort_event.set()
            await asyncio.wait_for(stop_task, timeout=1.0)

            assert stop_event.is_set()
            assert task.done()
            assert not task.cancelled()
        finally:
            runner.run_tracker.finish("test:private:c1")
            task.cancel()
            await asyncio.gather(task, stop_task, return_exceptions=True)


class TestMessageRouterAgentRunLifecycle:
    """AgentRunStarted/Cancelled/Finished are published per run."""

    async def _drain_nowait(self, event_bus: EventBus) -> None:
        if event_bus._pending_tasks:  # type: ignore[attr-defined]
            await asyncio.gather(
                *event_bus._pending_tasks,
                return_exceptions=True,  # type: ignore[attr-defined]
            )

    async def test_normal_run_emits_started_then_finished(self) -> None:
        agent = _MockAgentLoop(response="done")
        router, event_bus, _, _ = _make_router(agent=agent)
        seen: list[str] = []

        async def _capture(event: Any, ctx: Any) -> None:
            if isinstance(event, AgentRunStarted):
                seen.append("started")
            elif isinstance(event, AgentRunCancelled):
                seen.append("cancelled")
            elif isinstance(event, AgentRunFinished):
                seen.append(f"finished:{event.payload.terminal}")

        event_bus.subscribe(AgentRunStarted, _capture, priority=10)
        event_bus.subscribe(AgentRunCancelled, _capture, priority=10)
        event_bus.subscribe(AgentRunFinished, _capture, priority=10)

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=_inbound("hi"), session_id="test:private:c1"
                ),
                source="test",
            )
        )
        await router.stop()
        await self._drain_nowait(event_bus)

        assert seen == ["started", "finished:completed"]

    async def test_provider_error_done_emits_failed_finished(self) -> None:
        class _ProviderErrorAgent:
            async def run_stream(self, **kwargs: Any) -> Any:
                yield LoopEvent(
                    type="done",
                    final_response="Service temporarily unavailable.",
                    error="provider_auth_failed",
                )

        router, event_bus, _, _ = _make_router(agent=_ProviderErrorAgent())
        seen: list[tuple[str, str]] = []

        async def _capture(event: Any, ctx: Any) -> None:
            if isinstance(event, AgentRunFinished):
                seen.append((event.payload.terminal, event.payload.error))

        event_bus.subscribe(AgentRunFinished, _capture, priority=10)

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=_inbound("hi"), session_id="test:private:c1"
                ),
                source="test",
            )
        )
        await router.stop()
        await self._drain_nowait(event_bus)

        assert seen == [("failed", "provider_auth_failed")]


class TestMessageRouterMemory:
    async def test_history_loaded_from_memory(self) -> None:
        memory = _MockMemoryStore()
        await memory.ensure_session("test:private:c1")
        await memory.append_turn(
            "test:private:c1",
            ConversationTurn(role="user", content="hi", source="user_input"),
        )

        agent = _MockAgentLoop()
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)

        await router.start()
        inbound = _inbound("follow-up")
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=inbound, session_id="test:private:c1"),
                source="test",
            )
        )
        await router.stop()

        assert len(agent.calls) == 1
        history = agent.calls[0]["history_messages"]
        assert len(history) == 1
        assert history[0].content == "hi"

    async def test_active_session_override_uses_new_session_history(self) -> None:
        memory = _MockMemoryStore()
        await memory.ensure_session("test:private:c1")
        await memory.append_turn(
            "test:private:c1",
            ConversationTurn(role="user", content="old session", source="user_input"),
        )
        await memory.ensure_session("test:private:c1:new")

        agent = _MockAgentLoop()
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)
        router.set_active_session(
            ChatAddress(channel="test", target_type="private", target_id="c1"),
            "test:private:c1:new",
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("fresh start"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        assert len(agent.calls) == 1
        assert agent.calls[0]["history_messages"] == []
        assert len(memory.sessions["test:private:c1"]) == 1
        assert len(memory.sessions["test:private:c1:new"]) == 2

    async def test_memory_session_is_bound_to_active_workspace(
        self, tmp_path: Path
    ) -> None:
        manager = WorkspaceManager(tmp_path)
        manager.initialize()
        memory = _MockMemoryStore()
        agent = _MockAgentLoop()
        router, event_bus, _, _ = _make_router(
            agent=agent,
            memory=memory,
            workspace_manager=manager,
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("hello"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        assert memory.workspace_ids["test:private:c1"] == "default"

    async def test_turns_persisted_after_agent_run(self) -> None:
        memory = _MockMemoryStore()
        agent = _MockAgentLoop(response="answer")
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)

        await router.start()
        inbound = _inbound("question")
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=inbound, session_id="test:private:c1"),
                source="test",
            )
        )
        await router.stop()

        turns = memory.sessions["test:private:c1"]
        assert len(turns) == 2
        assert turns[0].role == "user"
        assert turns[0].content == "question"
        assert turns[0].metadata is not None
        assert turns[0].metadata["message_context"]["channel"] == "test"
        assert turns[0].metadata["message_context"]["sender_id"] == "u1"
        assert turns[1].role == "assistant"
        assert turns[1].content == "answer"

    async def test_assistant_envelope_output_is_cleaned_before_persist(self) -> None:
        memory = _MockMemoryStore()
        agent = _MockAgentLoop(
            response="[2026-05-10 14:03 +08 | test/private:c1 | u1]\nanswer"
        )
        router, event_bus, channel_registry, _ = _make_router(
            agent=agent,
            memory=memory,
        )

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=_inbound("question"),
                    session_id="test:private:c1",
                ),
                source="test",
            )
        )
        await router.stop()

        channel = channel_registry.get("test")
        assert isinstance(channel, _StubChannel)
        assert channel.sent[0][1].text == "answer"

        turns = memory.sessions["test:private:c1"]
        assert turns[1].role == "assistant"
        assert turns[1].content == "answer"

    async def test_observed_group_message_is_persisted_without_agent_run(self) -> None:
        from nahida_bot.plugins.base import ChatContext

        memory = _MockMemoryStore()
        agent = _MockAgentLoop(response="answer")
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)

        await router.start()
        inbound = InboundMessage(
            message_id="1",
            platform="test",
            chat_id="c1",
            user_id="u1",
            text="nearby context",
            raw_event={},
            is_group=True,
            chat_context=ChatContext(platform="test", chat_type="group"),
        )
        await event_bus.publish(
            MessageObserved(
                payload=MessagePayload(message=inbound, session_id="test:group:c1"),
                source="test",
            )
        )
        await router.stop()

        assert agent.calls == []
        turns = memory.sessions["test:group:c1"]
        assert len(turns) == 1
        assert turns[0].source == "group_observation"
        assert turns[0].metadata is not None
        assert turns[0].metadata["observed_only"] is True
        assert turns[0].metadata["triggered_agent"] is False

    async def test_persist_observed_message_records_target_metadata(self) -> None:
        memory = _MockMemoryStore()
        runner = SessionRunner(memory_store=memory)

        await runner.persist_observed_message(
            inbound=InboundMessage(
                message_id="m1",
                platform="test",
                chat_id="c1",
                user_id="u1",
                text="nearby context",
                raw_event={},
                is_group=True,
                mentions_bot=True,
                mentioned_user_ids=("bot-1",),
            ),
            session_id="test:private:c1",
            workspace_id="default",
        )

        turns = memory.sessions["test:private:c1"]
        assert len(turns) == 1
        assert memory.workspace_ids["test:private:c1"] == "default"
        assert turns[0].metadata is not None
        assert turns[0].metadata["observed_only"] is True
        assert turns[0].metadata["triggered_agent"] is False
        assert turns[0].metadata["mentions_bot"] is True
        assert turns[0].metadata["mentioned_user_ids"] == ["bot-1"]
        assert turns[0].metadata["message_context"]["chat_type"] == "group"

    async def test_observed_group_context_is_injected_on_trigger(self) -> None:
        memory = _MockMemoryStore()
        agent = _MockAgentLoop(response="answer")
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)

        await router.start()
        await event_bus.publish(
            MessageObserved(
                payload=MessagePayload(
                    message=InboundMessage(
                        message_id="1",
                        platform="test",
                        chat_id="c1",
                        user_id="u1",
                        text="Alice mentioned the deployment",
                        raw_event={},
                        is_group=True,
                    ),
                    session_id="test:private:c1",
                ),
                source="test",
            )
        )
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=InboundMessage(
                        message_id="2",
                        platform="test",
                        chat_id="c1",
                        user_id="u2",
                        text="@bot summarize",
                        raw_event={},
                        is_group=True,
                        mentions_bot=True,
                    ),
                    session_id="test:private:c1",
                ),
                source="test",
            )
        )
        await router.stop()

        assert len(agent.calls) == 1
        history = agent.calls[0]["history_messages"]
        prompt = agent.calls[0]["user_message"]
        assert prompt.index("Alice mentioned the deployment") < prompt.index(
            "@bot summarize"
        )
        assert 'role="group_message"' in prompt
        assert 'role="current_request"' in prompt
        assert memory.get_recent_calls == 1
        assert all(
            not (
                isinstance(message.metadata, dict)
                and message.metadata.get("observed_only") is True
            )
            for message in history
        )

    async def test_group_timeline_orders_late_observation_and_resolves_own_reply(
        self,
    ) -> None:
        memory = _MockMemoryStore()
        agent = _MockAgentLoop(response="I saw the image")
        router, bus, _, _ = _make_router(
            agent=agent, memory=memory, config=RouterConfig(reply_to_inbound=True)
        )
        session_id = "test:group:c1"
        group = ChatContext(platform="test", chat_type="group")
        before = datetime.now(UTC) - timedelta(seconds=10)
        first = replace(
            _inbound("What is in the image?"),
            chat_context=group,
            is_group=True,
            message_id="request-1",
            timestamp=before.timestamp(),
            mentions_bot=True,
        )
        await router.start()
        try:
            result = await bus.publish(
                MessageReceived(MessagePayload(first, session_id), source="test")
            )
            assert not result.failures
            assert router._runner is not None
            active = router._runner.run_tracker.get(session_id)
            assert active is not None
            await asyncio.wait_for(active.task, timeout=3)
            replies = [
                turn for turn in memory.sessions[session_id] if turn.role == "assistant"
            ]
            assert len(replies) == 1
            assert replies[0].source == "group_delivery"
            assert replies[0].metadata["message_id"] == "msg_1"
            assert replies[0].metadata["reply_to"] == "request-1"

            image = replace(
                first,
                text="[Image]",
                user_id="u2",
                message_id="picture",
                timestamp=(before - timedelta(seconds=2)).timestamp(),
                mentions_bot=False,
                attachments=[
                    InboundAttachment(
                        kind="image",
                        platform_id="image-id",
                        alt_text="A red balloon above a desk",
                    )
                ],
            )
            await bus.publish(
                MessageObserved(MessagePayload(image, session_id), source="test")
            )
            second = replace(
                first,
                text="I meant the one above",
                message_id="request-2",
                reply_to="msg_1",
                timestamp=datetime.now(UTC).timestamp(),
            )
            # The Windows wall clock may give adjacent events identical times.
            await asyncio.sleep(0.025)
            await bus.publish(
                MessageObserved(
                    MessagePayload(
                        replace(
                            image,
                            text="A later bystander message",
                            message_id="later",
                            timestamp=datetime.now(UTC).timestamp(),
                            attachments=[],
                        ),
                        session_id,
                    ),
                    source="test",
                )
            )
            await bus.publish(
                MessageReceived(MessagePayload(second, session_id), source="test")
            )
        finally:
            await router.stop()

        prompt = agent.calls[1]["user_message"]
        expected = [
            "A red balloon above a desk",
            "What is in the image?",
            "I saw the image",
            "I meant the one above",
            "A later bystander message",
        ]
        offsets = [prompt.index(text) for text in expected]
        assert offsets == sorted(offsets)
        assert prompt.count("I saw the image") == 1
        assert 'role="bot_message"' in prompt
        assert "message_id: msg_1\n" in prompt
        assert "reply_to_message_id: msg_1\n" in prompt
        assert prompt.count('role="current_request"') == 1

    async def test_observed_context_skips_duplicate_current_trigger(self) -> None:
        memory = _MockMemoryStore()
        agent = _MockAgentLoop(response="answer")
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)

        await router.start()
        await event_bus.publish(
            MessageObserved(
                payload=MessagePayload(
                    message=InboundMessage(
                        message_id="1",
                        platform="test",
                        chat_id="c1",
                        user_id="u1",
                        text="same message",
                        raw_event={},
                        is_group=True,
                        timestamp=123.0,
                    ),
                    session_id="test:private:c1",
                ),
                source="test",
            )
        )
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=InboundMessage(
                        message_id="1",
                        platform="test",
                        chat_id="c1",
                        user_id="u1",
                        text="same message",
                        raw_event={},
                        is_group=True,
                        timestamp=123.0,
                        mentions_bot=True,
                    ),
                    session_id="test:private:c1",
                ),
                source="test",
            )
        )
        await router.stop()

        assert len(agent.calls) == 1
        prompt = agent.calls[0]["user_message"]
        assert prompt.count("same message") == 1
        assert 'role="group_message"' not in prompt

    async def test_set_active_session_persists_override(self) -> None:
        memory = _MockMemoryStore()
        router, _, _, _ = _make_router(memory=memory)

        router.set_active_session(
            ChatAddress(channel="test", target_type="private", target_id="c1"),
            "test:private:c1:abc",
        )

        # Fire-and-forget persistence needs a loop tick to complete
        await asyncio.sleep(0)
        assert memory.persisted_overrides == {"test:private:c1": "test:private:c1:abc"}

    async def test_active_session_restored_on_start(self) -> None:
        memory = _MockMemoryStore()
        memory.persisted_overrides["test:private:c1"] = "test:private:c1:xyz"

        agent = _MockAgentLoop()
        router, _event_bus, _, _ = _make_router(agent=agent, memory=memory)

        # Override was NOT set via set_active_session — only in persisted storage
        assert (
            router.get_active_session_id(
                ChatAddress(channel="test", target_type="private", target_id="c1")
            )
            == "test:private:c1"
        )

        await router.start()
        # After start, the persisted override should be loaded
        assert (
            router.get_active_session_id(
                ChatAddress(channel="test", target_type="private", target_id="c1")
            )
            == "test:private:c1:xyz"
        )
        await router.stop()

    async def test_restored_session_used_for_message_dispatch(self) -> None:
        memory = _MockMemoryStore()
        await memory.ensure_session("test:private:c1")
        await memory.append_turn(
            "test:private:c1",
            ConversationTurn(role="user", content="old", source="user_input"),
        )
        await memory.ensure_session("test:private:c1:restored")
        memory.persisted_overrides["test:private:c1"] = "test:private:c1:restored"

        agent = _MockAgentLoop()
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("hello"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        # Agent should have been called with the restored session's (empty) history
        assert len(agent.calls) == 1
        assert agent.calls[0]["history_messages"] == []


class TestGroupDialogueContinuity:
    """Issue #37: group dialogue history is bounded to the current conversation
    segment via a time-gap continuity gate, so stale dialogue from a different
    conversation is dropped while the fresh observed window is retained."""

    @staticmethod
    def _record(
        role: str,
        content: str,
        created_at: datetime,
        *,
        observed: bool = False,
    ) -> MemoryRecord:
        metadata = {"observed_only": True} if observed else None
        return MemoryRecord(
            turn_id=0,
            session_id="test:group:c1",
            turn=ConversationTurn(
                role=role,
                content=content,
                metadata=metadata,
                created_at=created_at,
            ),
        )

    def _cutoff(
        self,
        records: list[MemoryRecord],
        *,
        timestamp: float,
        chat_type: str = "group",
        gap: int = 1800,
    ) -> datetime | None:
        runner = SessionRunner(group_context_continuity_gap_seconds=gap)
        ctx = MessageContext(
            chat_type=chat_type, chat_id="c1", channel="test", timestamp=timestamp
        )
        return runner._group_dialogue_cutoff(records, message_context=ctx)

    def _topic_cutoff(
        self,
        records: list[MemoryRecord],
        *,
        timestamp: float,
        gap: int = 300,
    ) -> datetime | None:
        runner = SessionRunner(group_context_topic_gap_seconds=gap)
        ctx = MessageContext(
            chat_type="group", chat_id="c1", channel="test", timestamp=timestamp
        )
        return runner._group_topic_cutoff(records, message_context=ctx)

    def test_disabled_gap_returns_none(self) -> None:
        now = datetime.now(UTC)
        records = [self._record("user", "hi", now - timedelta(hours=2))]
        assert self._cutoff(records, timestamp=now.timestamp(), gap=0) is None

    def test_private_chat_returns_none(self) -> None:
        now = datetime.now(UTC)
        records = [self._record("user", "hi", now - timedelta(hours=2))]
        assert (
            self._cutoff(records, timestamp=now.timestamp(), chat_type="private")
            is None
        )

    def test_no_prior_dialogue_returns_none(self) -> None:
        now = datetime.now(UTC)
        records = [
            self._record(
                "user", "ambient chatter", now - timedelta(seconds=60), observed=True
            )
        ]
        assert self._cutoff(records, timestamp=now.timestamp()) is None

    def test_stale_dialogue_all_dropped_when_gap_exceeds_threshold(self) -> None:
        now = datetime.now(UTC)
        stale = now - timedelta(hours=2)
        records = [
            self._record("user", "stale question", stale),
            self._record("assistant", "stale answer", stale + timedelta(seconds=5)),
        ]
        cutoff = self._cutoff(records, timestamp=now.timestamp())
        assert cutoff is not None
        # New conversation → every prior dialogue turn falls below the cutoff.
        assert all(record.turn.created_at < cutoff for record in records)

    def test_recent_dialogue_kept_within_gap(self) -> None:
        now = datetime.now(UTC)
        recent = now - timedelta(minutes=5)
        records = [
            self._record("user", "recent question", recent),
            self._record("assistant", "recent answer", recent + timedelta(seconds=5)),
        ]
        cutoff = self._cutoff(records, timestamp=now.timestamp())
        assert cutoff is None  # No earlier segment to exclude, including its first run.

    def test_internal_segment_boundary_drops_older_segment(self) -> None:
        now = datetime.now(UTC)
        old_segment = now - timedelta(hours=3)
        current_segment = now - timedelta(minutes=5)  # >30min gap before it
        records = [
            self._record("user", "old segment q", old_segment),
            self._record(
                "assistant", "old segment a", old_segment + timedelta(seconds=5)
            ),
            self._record("user", "current segment q", current_segment),
            self._record(
                "assistant", "current segment a", current_segment + timedelta(seconds=5)
            ),
        ]
        cutoff = self._cutoff(records, timestamp=now.timestamp())
        assert cutoff is not None
        kept = [r.turn.content for r in records if r.turn.created_at >= cutoff]
        assert "current segment q" in kept
        assert "current segment a" in kept
        assert "old segment q" not in kept
        assert "old segment a" not in kept

    def test_topic_gap_starts_fresh_automatic_context(self) -> None:
        now = datetime.now(UTC)
        records = [
            self._record("user", "old ambient topic", now - timedelta(minutes=10))
        ]

        cutoff = self._topic_cutoff(records, timestamp=now.timestamp())

        assert cutoff == now
        assert records[0].turn.created_at < cutoff

    def test_topic_gap_keeps_only_latest_ambient_segment(self) -> None:
        now = datetime.now(UTC)
        latest_segment = now - timedelta(minutes=2)
        records = [
            self._record("user", "old ambient topic", now - timedelta(minutes=12)),
            self._record("user", "new topic starts", latest_segment),
            self._record("user", "new topic continues", now - timedelta(minutes=1)),
        ]

        cutoff = self._topic_cutoff(records, timestamp=now.timestamp())

        assert cutoff == latest_segment
        kept = [r.turn.content for r in records if r.turn.created_at >= cutoff]
        assert kept == ["new topic starts", "new topic continues"]

    @pytest.mark.parametrize("in_recent_rows", [True, False])
    async def test_explicit_reply_restores_anchor_outside_topic_window(
        self, in_recent_rows: bool
    ) -> None:
        memory = _MockMemoryStore()
        old_at = datetime.now(UTC) - timedelta(minutes=10)
        memory.sessions["test:group:c1"] = [
            ConversationTurn(
                role="user",
                content="the exact old message being discussed",
                source="group_observation",
                created_at=old_at,
                metadata={
                    "observed_only": True,
                    "message_id": "old-message",
                    "message_context": {
                        "timestamp": old_at.timestamp(),
                        "channel": "test",
                        "chat_type": "group",
                        "chat_id": "c1",
                        "sender_id": "u2",
                        "sender_display_name": "Alice",
                        "message_id": "old-message",
                    },
                },
            )
        ]
        anchor = memory.sessions["test:group:c1"][0]
        if not in_recent_rows:
            memory.sessions["test:group:c1"].clear()
        memory.find_turn_by_message_id = AsyncMock(
            return_value=MemoryRecord(1, "test:group:c1", anchor)
        )
        agent = _MockAgentLoop(response="reply")
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=InboundMessage(
                        message_id="current-message",
                        platform="test",
                        chat_id="c1",
                        user_id="u1",
                        text="what do you think about this?",
                        raw_event={},
                        is_group=True,
                        reply_to="old-message",
                        timestamp=datetime.now(UTC).timestamp(),
                    ),
                    session_id="test:group:c1",
                ),
                source="test",
            )
        )
        await router.stop()

        prompt = agent.calls[0]["user_message"]
        assert prompt.count("the exact old message being discussed") == 1
        assert "message_id: old-message" in prompt
        assert "reply_to_message_id: old-message" in prompt
        assert prompt.index("the exact old message") < prompt.index("what do you think")
        if in_recent_rows:
            memory.find_turn_by_message_id.assert_not_awaited()
        else:
            memory.find_turn_by_message_id.assert_awaited_once_with(
                "old-message", session_id="test:group:c1"
            )

    @pytest.mark.parametrize("minutes", [28, 46, 80])
    async def test_group_dialogue_survives_ambient_gap_on_trigger(
        self, minutes
    ) -> None:
        memory = _MockMemoryStore()
        stale_at = datetime.now(UTC) - timedelta(minutes=minutes)
        memory.sessions["test:group:c1"] = [
            ConversationTurn(
                role="user",
                content="an older bystander topic",
                source="group_observation",
                metadata={"observed_only": True},
                created_at=stale_at,
            ),
            ConversationTurn(
                role="user",
                content="save the game UID roster",
                source="user_input",
                created_at=stale_at,
            ),
            ConversationTurn(
                role="assistant",
                content="saved the roster",
                source="agent",
                created_at=stale_at + timedelta(seconds=5),
            ),
        ]
        agent = _MockAgentLoop(response="fresh reply")
        router, event_bus, _, _ = _make_router(agent=agent, memory=memory)

        await router.start()
        # Recent observed chatter inside the observed-context TTL window.
        await event_bus.publish(
            MessageObserved(
                payload=MessagePayload(
                    message=InboundMessage(
                        message_id="o1",
                        platform="test",
                        chat_id="c1",
                        user_id="u2",
                        text="someone chatting recently",
                        raw_event={},
                        is_group=True,
                    ),
                    session_id="test:group:c1",
                ),
                source="test",
            )
        )
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(
                    message=InboundMessage(
                        message_id="t1",
                        platform="test",
                        chat_id="c1",
                        user_id="u1",
                        text="@bot now please",
                        raw_event={},
                        is_group=True,
                        mentions_bot=True,
                        timestamp=datetime.now(UTC).timestamp(),
                    ),
                    session_id="test:group:c1",
                ),
                source="test",
            )
        )
        await router.stop()

        assert len(agent.calls) == 1
        prompt = agent.calls[0]["user_message"]
        assert "an older bystander topic" not in prompt
        assert prompt.count("save the game UID roster") == 1
        assert prompt.count("saved the roster") == 1
        assert prompt.count('role="current_request"') == 1
        assert prompt.index("someone chatting recently") < prompt.index(
            "@bot now please"
        )


class TestMessageRouterSentinel:
    """Sentinel token suppression in the streaming reply path."""

    async def test_no_reply_suppresses_send(self) -> None:
        agent = _MockAgentLoop(response="NO_REPLY")
        router, event_bus, channel_registry, _ = _make_router(agent=agent)
        channel = channel_registry.get("test")
        assert channel is not None

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("hello"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        assert isinstance(channel, _StubChannel)
        assert len(channel.sent) == 0

    async def test_heartbeat_ok_suppresses_send(self) -> None:
        agent = _MockAgentLoop(response="HEARTBEAT_OK")
        router, event_bus, channel_registry, _ = _make_router(agent=agent)
        channel = channel_registry.get("test")
        assert channel is not None

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("check"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        assert isinstance(channel, _StubChannel)
        assert len(channel.sent) == 0

    async def test_trailing_no_reply_sends_remaining(self) -> None:
        agent = _MockAgentLoop(response="Summary of results\nNO_REPLY")
        router, event_bus, channel_registry, _ = _make_router(agent=agent)
        channel = channel_registry.get("test")
        assert channel is not None

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("report"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        assert isinstance(channel, _StubChannel)
        assert len(channel.sent) == 1
        assert channel.sent[0][1].text == "Summary of results"

    async def test_sentinel_disabled_sends_raw(self) -> None:
        agent = _MockAgentLoop(response="NO_REPLY")
        config = RouterConfig(enable_silent_reply=False)
        router, event_bus, channel_registry, _ = _make_router(
            agent=agent, config=config
        )
        channel = channel_registry.get("test")
        assert channel is not None

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("hello"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        assert isinstance(channel, _StubChannel)
        assert len(channel.sent) == 1
        assert channel.sent[0][1].text == "NO_REPLY"

    async def test_json_envelope_no_reply_suppresses(self) -> None:
        agent = _MockAgentLoop(response='{"action": "NO_REPLY"}')
        router, event_bus, channel_registry, _ = _make_router(agent=agent)
        channel = channel_registry.get("test")
        assert channel is not None

        await router.start()
        await event_bus.publish(
            MessageReceived(
                payload=MessagePayload(message=_inbound("hello"), session_id=""),
                source="test",
            )
        )
        await router.stop()

        assert isinstance(channel, _StubChannel)
        assert len(channel.sent) == 0
