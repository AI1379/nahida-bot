"""M5 compatibility matrix against real installed plugin classes and SQLite.

Mocks replace only the external transport/provider. No Telegram updates, GitHub
comments, model calls or network requests leave this process.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import httpx
import pytest
from nahida_bot_sdk.desktop import DesktopSurfaceContext
from nahida_bot_sdk.services import PluginServiceContext

from nahida_bot.agent.providers import ToolCall
from nahida_bot.core.channel_registry import ChannelRegistry
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.config import Settings
from nahida_bot.core.context import SessionContext, current_session
from nahida_bot.core.events import EventBus, EventContext
from nahida_bot.core.tasks import TaskManager
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.sqlite_plugin_data_repo import (
    SQLitePluginDataRepository,
)
from nahida_bot.gateway.services.webhost import WebHostService
from nahida_bot.identity.authorization import AuthorizationGate
from nahida_bot.plugins.catalog import require_plugin_native
from nahida_bot.plugins.daily_brief.models import BriefPreferences
from nahida_bot.plugins.manager import PluginManager, PluginState
from nahida_bot.plugins.tool_executor import RegistryToolExecutor
from tests.test_m4_permits import _batch

OWNER = "test:user:alice"
OTHER = "test:user:bob"
CHAT = "test:group:123"
ROOT = Path(__file__).resolve().parents[1] / "nahida_bot"


class _PausedTimers(TaskManager):
    """Avoid real-time poll ticks while retaining generation/owner checks."""

    def spawn_interval(self, name, func, **kwargs):
        return super().spawn_interval(name, func, **(kwargs | {"initial_delay": 3600}))


@pytest.fixture(params=["python", "rust"])
async def host(request, tmp_path, monkeypatch):
    native = None
    if request.param == "rust":
        try:
            native = require_plugin_native()
        except RuntimeError:
            if os.getenv("NAHIDA_REQUIRE_M5") == "1":
                raise
            pytest.skip("M5 wheel not installed")

    def refuse_network(*args, **kwargs):
        pytest.fail("an external network operation escaped the plugin fixture")

    monkeypatch.setattr("socket.socket.connect", refuse_network)
    db = DatabaseEngine(tmp_path / "plugins.db")
    await db.initialize()
    tasks = _PausedTimers()
    channels = ChannelRegistry()
    web = WebHostService()
    router = SimpleNamespace(
        get_session_run_status=lambda _: {"active": False},
        get_active_session_id=lambda address: address.chat_key,
    )
    app = SimpleNamespace(message_router=router, media_store=None)
    bus = EventBus(EventContext(app=app, settings=Settings(), logger=Mock()))
    data = SQLitePluginDataRepository(db)
    manager = PluginManager(
        bus,
        plugin_backend=request.param,
        channel_registry=channels,
        webhost_service=web,
        plugin_data_repo=data,
        task_manager=tasks,
    )
    try:
        await manager.discover([ROOT / "plugins", ROOT / "channels"])
        yield SimpleNamespace(
            manager=manager,
            db=db,
            tasks=tasks,
            channels=channels,
            web=web,
            bus=bus,
            data=data,
            native=native,
        )
    finally:
        await manager.shutdown_all()
        await tasks.shutdown(timeout=1)
        await bus.shutdown(timeout=1)
        await db.close()
        if native:
            assert all(
                manager.catalog_status[key] == 0
                for key in (
                    "active",
                    "preparing",
                    "entries",
                    "objects",
                    "calls",
                    "restart_required",
                )
            ), manager.catalog_status


async def _enable(host, owner, **config):
    host.manager.apply_config(owner, config)
    await host.manager.enable(owner)
    record = host.manager.get_record(owner)
    assert record.state is PluginState.ENABLED, record.error_message
    return record.instance


@contextmanager
def _identity(actor):
    session = SessionContext(
        "test",
        "123",
        CHAT,
        chat_address=ChatAddress.parse(CHAT),
        sender_account_key="test:user:alias",
        authenticated_account_key=actor,
    )
    token = current_session.set(session)
    try:
        yield
    finally:
        current_session.reset(token)


async def _desktop(host, service, operation, actor=OWNER, **args):
    return await host.manager.service_registry.call(
        service,
        operation,
        args,
        PluginServiceContext(actor, node_id="pc"),
        desktop=True,
    )


async def test_one_permit_todo_cas_and_desktop_isolation(host, monkeypatch):
    plugin = await _enable(host, "todo")
    surface = host.manager.desktop_surface_registry
    refreshed = Mock(return_value=None)
    surface.set_change_callback(refreshed)
    pool = host.native.PermitPool(1) if host.native else None
    executor = RegistryToolExecutor(host.manager.tool_registry, permit_pool=pool)
    day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    create = dict(title="design review", planned_on=day, operation_id="create-1")
    cas = host.data.compare_and_set
    observations = []

    async def compare_and_set(owner, key, expected, value, *, guard=None):
        if pool:
            assert pool.snapshot == (0, 1, 0) and guard is not None
        changed = await cas(owner, key, expected, value, guard=guard)
        observations.append((owner, changed))
        return changed

    with monkeypatch.context() as patch:
        patch.setattr(host.data, "compare_and_set", compare_and_set)
        with _identity(OWNER):
            result = await _batch(
                executor, AuthorizationGate(), ToolCall("first", "todo_add", create)
            )
            first = json.loads(result["output"])["task"]
            again = await _batch(
                executor, AuthorizationGate(), ToolCall("second", "todo_add", create)
            )
            assert json.loads(again["output"])["task"] == first
    assert observations == [("todo", True), ("todo", False)]
    assert first["owner"] == OWNER and first["revision"] == 1
    assert refreshed.call_count >= 2
    if pool:
        assert pool.snapshot == (1, 0, 0)
        assert host.manager.catalog_status["calls"] == 0

    async def snapshot(actor):
        return await surface.collect(
            DesktopSurfaceContext(
                node_id="pc",
                actor_account_key=actor,
                metadata={"actor_account_key": OWNER},
            )
        )

    own, other = await asyncio.gather(snapshot(OWNER), snapshot(OTHER))
    assert {x.id for x in own} == {"drawer", "today"}
    assert all(
        x.owner_plugin_id == "todo" and x.view.items[0].text == create["title"]
        for x in own
    )
    assert len(other) == 2 and all(x.view.items == [] for x in other)
    assert await snapshot("") == []
    with pytest.raises(ValueError, match="not found"):
        await _desktop(
            host,
            "todo:tasks.v1",
            "update",
            OTHER,
            task_id=first["id"],
            expected_revision=1,
            status="done",
            operation_id="spoof",
        )
    with pytest.raises(PermissionError):
        await _desktop(host, "todo:tasks.v1", "list", "")
    update = dict(
        task_id=first["id"], expected_revision=1, status="done", operation_id="update-1"
    )
    done = await _desktop(host, "todo:tasks.v1", "update", **update)
    assert done["task"]["revision"] == 2
    assert await _desktop(host, "todo:tasks.v1", "update", **update) == done
    with pytest.raises(ValueError, match="changed"):
        await _desktop(
            host, "todo:tasks.v1", "update", **(update | {"operation_id": "late"})
        )
    if host.native:
        with _identity(OTHER), pytest.raises(PermissionError):
            await plugin.api.call_plugin_service(
                "todo:tasks.v1", "list", {}, actor_account_key=OWNER
            )
    await host.manager.disable("todo")
    assert not await snapshot(OWNER)
    assert host.manager.tool_registry.get("todo_add") is None
    with pytest.raises(ValueError, match="unavailable"):
        await _desktop(host, "todo:tasks.v1", "list")
    await host.manager.enable("todo")
    assert (await _desktop(host, "todo:tasks.v1", "list"))["items"] == [done["task"]]


async def test_brief_and_outbox_share_versioned_services_after_reenable(
    host, monkeypatch
):
    for owner in ("todo", "notification-router", "daily-brief"):
        await _enable(host, owner)
    now = datetime(2026, 10, 30, 0, 5, tzinfo=UTC)
    monkeypatch.setattr(
        "nahida_bot.plugins.scheduled_services.datetime",
        SimpleNamespace(now=now.astimezone),
    )
    await _desktop(
        host,
        "todo:tasks.v1",
        "create",
        title="one thing",
        operation_id="task-1",
        planned_on="2026-10-30",
    )
    await _desktop(host, "daily-brief:briefs.v1", "configure", enabled=True)
    brief = host.manager.get_record("daily-brief").instance
    await brief.run_due(OWNER, BriefPreferences(enabled=True), now)
    await host.manager.disable("daily-brief")
    await host.manager.enable("daily-brief")
    again = host.manager.get_record("daily-brief").instance
    await again.run_due(OWNER, BriefPreferences(enabled=True), now)
    records = (await _desktop(host, "notification-router:notifications.v1", "list"))[
        "items"
    ]
    assert len(records) == 1 and records[0]["source"] == "daily-brief"
    assert "one thing" in records[0]["request"]["body"]
    assert (
        await _desktop(host, "notification-router:notifications.v1", "list", OTHER)
    )["items"] == []
    with pytest.raises(PermissionError, match="Only server plugins"):
        await _desktop(host, "notification-router:notifications.v1", "submit")


async def test_calendar_provider_lost_write_ack_reconciles_one_business_operation(
    host, monkeypatch
):
    from nahida_bot.plugins.caldav.transport import DavClient

    methods = []
    received = {}

    async def peer(request):
        href = str(request.url)
        methods.append(request.method)
        if request.method == "GET":
            if href not in received:
                return httpx.Response(404)
            return httpx.Response(200, headers={"ETag": '"v1"'}, content=received[href])
        assert request.method == "PUT" and request.headers["If-None-Match"] == "*"
        assert href not in received
        received[href] = await request.aread()
        raise httpx.ReadTimeout("lost receipt", request=request)

    def init(client, config, password):
        assert password == "synthetic"
        client.config = config
        client.http = httpx.AsyncClient(transport=httpx.MockTransport(peer))

    monkeypatch.setattr(DavClient, "__init__", init)
    monkeypatch.setattr(
        DavClient,
        "collection",
        AsyncMock(return_value="https://local.invalid/offline/"),
    )
    monkeypatch.setenv("M5_OFFLINE_PASSWORD", "synthetic")
    await _enable(
        host,
        "caldav",
        connections={
            "fake": {
                "url": "https://local.invalid/",
                "username": "fixture",
                "password_env": "M5_OFFLINE_PASSWORD",
            }
        },
        bindings={
            OWNER: {"calendar": {"connection": "fake", "write_collection": "/offline/"}}
        },
    )
    await _enable(host, "calendar", backends={OWNER: "caldav:calendar.v1"})
    with pytest.raises(PermissionError, match="not exposed"):
        await _desktop(host, "caldav:calendar.v1", "create")
    args = dict(
        title="single event",
        start="2026-11-06T09:00:00+08:00",
        end="2026-11-06T10:00:00+08:00",
        operation_id="stable-1",
        allow_conflicts=True,
    )
    with pytest.raises(ValueError, match="write_outcome_unknown_query_before_retry"):
        await _desktop(host, "calendar:events.v1", "create", **args)
    assert methods == ["GET", "PUT"]
    with pytest.raises(ValueError, match="No calendar source"):
        await _desktop(host, "calendar:events.v1", "create", OTHER, **args)
    await host.manager.disable("caldav")
    await host.manager.enable("caldav")
    result = await _desktop(host, "calendar:events.v1", "create", **args)
    assert (
        result["event"]["title"] == args["title"]
        and result["event"]["revision"] == '"v1"'
    )
    assert methods == ["GET", "PUT", "GET"] and len(received) == 1
    assert b"X-NAHIDA-OPERATION:stable-1" in next(iter(received.values()))
    with pytest.raises(ValueError, match="operation_key_already_used"):
        await _desktop(
            host, "calendar:events.v1", "create", **(args | {"title": "rebound"})
        )
    assert methods.count("PUT") == 1


async def test_mcp_dynamic_batch_revokes_before_disconnecting(host, monkeypatch):
    from nahida_bot.plugins.mcp.config import MCPServerConfig
    from tests.test_mcp_plugin import _make_mcp_tool

    old_calls = []
    registry = host.manager.tool_registry
    disconnected = []

    class Connection:
        is_connected = True

        def __init__(self, key, cfg):
            self.server_key = key

        async def connect(self):
            pass

        async def list_tools(self):
            return [_make_mcp_tool("one"), _make_mcp_tool("two")]

        async def call_tool(self, name, args):
            old_calls.append((name, args))
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="local")])

        async def disconnect(self):
            disconnected.append((registry.get("demo__one"), registry.get("demo__two")))
            self.is_connected = False

    monkeypatch.setattr("nahida_bot.plugins.mcp.plugin.MCPServerConnection", Connection)
    plugin = await _enable(
        host, "mcp", allowed_dynamic_url_prefixes=["https://mock.invalid/"]
    )
    config = MCPServerConfig(transport="sse", url="https://mock.invalid/demo")
    assert registry.get("mcp_add_server").requires_admin
    assert registry.get("mcp_remove_server").requires_admin
    before = host.manager.catalog_status.get("version")
    added = await plugin.add_server("demo", config)
    assert added["tool_count"] == 2
    first = registry.get("demo__one")
    assert await first.handler() == "local"
    assert old_calls == [("one", {})]
    if host.native:
        assert host.manager.catalog_status["version"] == before + 1
    assert (await plugin.remove_server("demo"))["tools_unregistered"] == 2
    assert not registry.get("demo__one") and not registry.get("demo__two")
    assert await plugin.api.plugin_data_get("server:demo") is None
    assert len(disconnected) == 1
    if host.native:
        assert disconnected[0] == (None, None)
        assert host.manager.catalog_status["version"] == before + 2
    await plugin.add_server("demo", config)
    assert registry.get("demo__one") is not first
    if host.native:
        with pytest.raises(PermissionError):
            await first.handler()
        assert old_calls == [("one", {})]
    await host.manager.disable("mcp")
    assert len(disconnected) == 2 and not registry.all()


async def test_milky_real_allowlist_and_acknowledged_attachment(host, monkeypatch):
    from nahida_bot_sdk import Attachment, OutboundMessage

    from nahida_bot.core.events import MessageReceived, MessageSent
    from nahida_bot.core.outbound import ChannelAccessDenied, send_channel_message
    from nahida_bot.core.task_runtime.effects import Effect
    from nahida_bot.db.repositories.coordination import CoordinationStore
    from tests.test_milky_plugin import _FakeClient

    fake = _FakeClient()
    stream = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    monkeypatch.setattr(
        "nahida_bot.channels.milky.plugin.MilkyClient", lambda config: fake
    )
    monkeypatch.setattr(
        "nahida_bot.channels.milky.plugin.MilkyEventStream", lambda *args: stream
    )
    await _enable(
        host,
        "milky",
        access_mode="allowlist",
        allowed_groups=["20001"],
        cache_media_on_receive=False,
    )
    async with asyncio.timeout(2):
        while not stream.start.await_count:
            await asyncio.sleep(0)
    stream.start.assert_awaited_once()
    host.channels.coordination_store = CoordinationStore(host.db)
    if host.native:
        host.channels.delivery_permits = host.native.PermitPool(1)
    inbound = []
    sent = []
    host.bus.subscribe(
        MessageReceived, lambda event, ctx: inbound.append(event.payload)
    )
    host.bus.subscribe(MessageSent, lambda event, ctx: sent.append(event.payload))
    channel = host.channels.get("milky")
    for peer in (20002, 20001):
        await channel.handle_inbound_event(
            {
                "event_type": "message_receive",
                "data": {
                    "message_scene": "group",
                    "peer_id": peer,
                    "sender_id": 10001,
                    "message_seq": 123,
                    "time": 1700000000,
                    "segments": [
                        {"type": "mention", "data": {"user_id": 999, "name": "bot"}},
                        {"type": "text", "data": {"text": " ping"}},
                    ],
                },
            }
        )
    assert [item.session_id for item in inbound] == ["milky:group:20001"]
    message = OutboundMessage(
        text="note", attachments=[Attachment(type="video", path="file:///tmp/demo.mp4")]
    )
    with pytest.raises(ChannelAccessDenied):
        await send_channel_message(
            host.channels, "milky", "group:20002", message, event_bus=host.bus
        )
    assert not fake.group_messages and not sent
    for _ in range(2):
        receipt = await send_channel_message(
            host.channels,
            "milky",
            "group:20001",
            message,
            event_bus=host.bus,
            operation=Effect("milky", "upload", "fixture"),
        )
        assert receipt == "22"
    assert len(fake.group_messages) == len(sent) == 1
    assert fake.group_messages[0][0] == 20001
    assert any(
        getattr(segment, "uri", None) == "file:///tmp/demo.mp4"
        for segment in fake.group_messages[0][1]
    )
    assert sent[0].delivered_message_id == "22"
    assert await host.channels.coordination_store.pending_counts() == {
        "dispatching": 0,
        "unknown": 0,
    }
    await host.manager.disable("milky")
    assert fake.closed and host.channels.get("milky") is None
    stream.stop.assert_awaited_once()
    if host.native:
        with pytest.raises(PermissionError):
            await channel.send_message("group:20001", message)
        assert len(fake.group_messages) == 1


async def test_telegram_polling_never_overlaps_generations(host, monkeypatch):
    from nahida_bot_sdk import OutboundMessage

    from nahida_bot.channels.telegram.plugin import TelegramPlugin

    monkeypatch.delenv("TELEGRAM_PROXY", raising=False)

    class Poll:
        active = 0
        starts = 0
        peak = 0

    state = Poll()
    started = asyncio.Event()

    async def poll(instance):
        state.starts += 1
        state.active += 1
        state.peak = max(state.peak, state.active)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            state.active -= 1

    monkeypatch.setattr(TelegramPlugin, "_poll_loop", poll)
    bots = []

    def bot(**kwargs):
        value = AsyncMock()
        value.get_me.return_value = SimpleNamespace(id=101, username="offline")
        value.send_message.return_value = SimpleNamespace(message_id=1234)
        bots.append(value)
        return value

    monkeypatch.setattr("aiogram.Bot", bot)
    first = None
    for _ in range(2):
        started.clear()
        await _enable(host, "telegram", bot_token="synthetic", proxy="")
        await asyncio.wait_for(started.wait(), 2)
        assert state.active == 1
        channel = host.channels.get("telegram")
        if first and host.native:
            with pytest.raises(PermissionError):
                await first.send_message("123", OutboundMessage(text="stale"))
        assert (
            await channel.send_message(
                "123", OutboundMessage(text="hello", reply_to="99")
            )
            == "1234"
        )
        assert bots[-1].send_message.await_args.kwargs["reply_to_message_id"] == 99
        assert host.manager.tool_registry.get("download_media")
        await host.manager.disable("telegram")
        assert state.active == 0 and not host.manager.tool_registry.get(
            "download_media"
        )
        bots[-1].session.close.assert_awaited_once()
        first = channel
    assert state.starts == 2 and state.peak == 1
    assert [b.send_message.await_count for b in bots] == [1, 1]


async def test_github_one_webhook_one_event_one_comment(host, monkeypatch):
    from nahida_bot_sdk import OutboundMessage

    from nahida_bot.core.events import MessageReceived
    from tests.test_github_plugin import (
        REPO,
        WEBHOOK_SECRET,
        _comment_payload,
        _drain,
        _FakeClient,
        _request,
    )

    fake = _FakeClient()
    monkeypatch.setattr(
        "nahida_bot.channels.github.plugin.GitHubClient", lambda *args, **kwargs: fake
    )
    plugin = await _enable(
        host,
        "github",
        token="offline",
        webhook_secret=WEBHOOK_SECRET,
        allowed_repos=[REPO],
    )
    received = []
    host.bus.subscribe(
        MessageReceived, lambda event, ctx: received.append(event.payload)
    )

    async def dispatch(secret):
        request = _request(_comment_payload(), secret=secret)
        return (
            await host.web.dispatch(
                path=request.path,
                method=request.method,
                headers=request.headers,
                query={},
                body=request.body,
                client_host="local",
            )
        ).status_code

    assert await dispatch("wrong") == 403
    assert not received
    assert await dispatch(WEBHOOK_SECRET) == 202
    await _drain(plugin)
    assert await dispatch(WEBHOOK_SECRET) == 204
    assert [e.session_id for e in received] == [f"github:group:{REPO}#31"]
    channel = host.channels.get("github")
    assert (
        await channel.send_message(f"{REPO}#31", OutboundMessage(text="offline"))
        == "4242"
    )
    assert len(fake.comments) == 1
    assert host.manager.tool_registry.get("github_add_comment")
    await host.manager.disable("github")
    assert not host.manager.tool_registry.get("github_add_comment")
    assert fake.closed and await dispatch(WEBHOOK_SECRET) == 404


async def test_meme_library_admin_page_and_plugin_owned_alias(host, tmp_path):
    plugin = await _enable(
        host, "meme_library", directory=str(tmp_path / "gallery"), collect_enabled=True
    )
    bridge = host.manager.get_record("meme_library").api_bridge
    assert host.manager.command_registry.get(
        "表情"
    ) is host.manager.command_registry.get("meme")
    assert host.manager.tool_registry.get("meme_import").requires_admin
    assert host.manager.tool_registry.get("meme_collect")
    result = await bridge.dispatch_page_action("gallery", "list", {})
    assert result["total"] == 0 and result["collect_enabled"]
    with pytest.raises(LookupError):
        await bridge.dispatch_page_action("foreign", "list", {})
    await host.manager.disable("meme_library")
    assert not host.manager.command_registry.get("表情")
    with pytest.raises((RuntimeError, PermissionError)):
        await bridge.dispatch_page_action("gallery", "list", {})
    if host.native:
        with pytest.raises(PermissionError):
            await plugin.api.plugin_data_set("forbidden", True)


def _provider(host, handler):
    slot = SimpleNamespace(
        id="offline", default_model="mock", provider=SimpleNamespace(chat=handler)
    )
    host.manager.set_runtime_services(
        model_router=SimpleNamespace(
            resolve=lambda model: SimpleNamespace(
                slot=slot, model="mock", reason="offline"
            )
        )
    )


@pytest.mark.parametrize("session", ["test:group:g1", "test:group:g1:abc12345"])
async def test_joiner_real_context_projection_and_observation_trigger(host, session):
    from dataclasses import replace

    from nahida_bot_sdk.messaging import AgentContextRequest

    from nahida_bot.agent.providers import ProviderResponse
    from nahida_bot.core.events import AgentResponseRequested
    from nahida_bot.core.message_context import context_from_inbound
    from tests.test_conversation_joiner_plugin import _event
    from tests.test_social_continuity import _response

    chat = AsyncMock(return_value=ProviderResponse(content=_response(join=True)))
    _provider(host, chat)
    plugin = await _enable(
        host,
        "conversation_joiner",
        persona_context={"enabled": False},
        cooldown_seconds=0,
        debounce_seconds=0,
        prefilter={"sample_rate": 1.0, "keyword_sample_rate": 1.0},
        inner_thoughts={"enabled": True, "memory_enabled": False},
    )
    requests = []
    host.bus.subscribe(
        AgentResponseRequested, lambda event, ctx: requests.append(event.payload)
    )
    host.bus.context.app.message_router.get_active_session_id = lambda address: session
    observed = _event("share some cake")
    with _identity(OWNER):
        published = await host.bus.publish(observed)
        assert not published.failures
        async with asyncio.timeout(3):
            while plugin._tasks:
                await asyncio.sleep(0.01)
    assert (
        len(requests) == 1 and requests[0].requester_plugin_id == "conversation_joiner"
    )
    assert requests[0].session_id == session
    assert plugin._social_turn("test:group:g1", "", [], "m1").session_id == session
    assert requests[0].attention_frame.anchor_message_id == "m1"
    assert chat.await_count == 1
    request = AgentContextRequest(
        session,
        "proactive_join",
        "share some cake",
        context_from_inbound(observed.payload.message),
        background_message_ids=frozenset({"m1"}),
    )
    registry = host.manager.supplement_registry
    snapshot = await registry.collect_context(request)
    assert (
        len(snapshot) == 1 and snapshot[0][0] == "conversation_joiner:social_continuity"
    )
    assert "Curious about the cake" in snapshot[0][1]
    assert await registry.collect_context(replace(request, source="cron_trigger")) == []
    await host.manager.disable("conversation_joiner")
    assert await registry.collect_context(request) == []
    await host.bus.publish(observed)
    assert len(requests) == 1
    assert not host.manager.handler_registry.handlers_for_plugin("conversation_joiner")


async def test_joiner_retirement_cancels_delayed_provider_and_detaches_request(host):
    from nahida_bot.agent.providers import ProviderResponse
    from nahida_bot.core.events import AgentResponseRequested
    from tests.test_conversation_joiner_plugin import _event
    from tests.test_social_continuity import _response

    started = asyncio.Event()
    cancelled = asyncio.Event()
    requests = []
    identities = []

    async def provider(**kwargs):
        identities.append(current_session.get())
        if len(identities) == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return ProviderResponse(content=_response(join=True))

    _provider(host, provider)
    await _enable(
        host,
        "conversation_joiner",
        cooldown_seconds=0,
        debounce_seconds=0,
        persona_context={"enabled": False},
        prefilter={"sample_rate": 1.0, "keyword_sample_rate": 1.0},
    )
    host.bus.subscribe(
        AgentResponseRequested, lambda event, ctx: requests.append(event.payload)
    )
    with _identity(OWNER):
        assert not (await host.bus.publish(_event("old observation"))).failures
        await asyncio.wait_for(started.wait(), 2)
        assert current_session.get().actor_account_key == OWNER
    await host.manager.disable("conversation_joiner")
    assert cancelled.is_set() and not requests
    if host.native:
        assert identities == [None]
    await host.manager.enable("conversation_joiner")
    assert not (await host.bus.publish(_event("new observation"))).failures
    async with asyncio.timeout(2):
        while not requests:
            await asyncio.sleep(0.01)
    assert len(requests) == 1 and requests[0].message.text == "new observation"
    assert all(
        msg.text != "old observation" for msg in requests[0].attention_frame.messages
    )


@pytest.mark.parametrize("host", ["rust"], indirect=True)
async def test_untrusted_channel_fact_rejected_without_dispatch(host):
    from dataclasses import replace

    from nahida_bot.core.events import MessageObserved
    from tests.test_conversation_joiner_plugin import _event

    channel_data = []
    host.bus.subscribe(
        MessageObserved, lambda event, ctx: channel_data.append(event.payload)
    )
    plugin = await _enable(host, "todo")
    event = _event("forged")
    with pytest.raises(PermissionError):
        await plugin.api.publish_event(
            replace(event, payload=replace(event.payload, actor_account_key=OTHER))
        )
    with pytest.raises(PermissionError):
        await plugin.api.publish_event(event)
    with pytest.raises(PermissionError):
        await plugin.api.plugin_secret_get("unapproved")
    assert channel_data == []


@pytest.mark.parametrize("host", ["rust"], indirect=True)
async def test_mcp_stale_listing_cannot_publish_after_disconnect(host, monkeypatch):
    from nahida_bot.plugins.mcp.config import MCPServerConfig
    from tests.test_mcp_plugin import _make_mcp_tool

    entered = asyncio.Event()
    release = asyncio.Event()

    async def listing():
        entered.set()
        await release.wait()
        return [_make_mcp_tool("stale")]

    connection = SimpleNamespace(
        server_key="demo",
        is_connected=True,
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        list_tools=listing,
    )
    monkeypatch.setattr(
        "nahida_bot.plugins.mcp.plugin.MCPServerConnection", lambda *args: connection
    )
    plugin = await _enable(
        host, "mcp", allowed_dynamic_url_prefixes=["https://mock.invalid/"]
    )
    adding = asyncio.create_task(
        plugin.add_server(
            "demo", MCPServerConfig(transport="sse", url="https://mock.invalid/demo")
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert (await plugin.remove_server("demo"))["status"] == "removed"
        assert not host.manager.tool_registry.get("demo__stale")
        release.set()
        with pytest.raises(RuntimeError, match="replaced|version"):
            await adding
        assert not host.manager.tool_registry.get("demo__stale")
        assert await plugin.api.plugin_data_get("server:demo") is None
        connection.disconnect.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(adding, return_exceptions=True)


@pytest.mark.parametrize("host", ["rust"], indirect=True)
async def test_mcp_real_session_lifecycle_keeps_cancel_scope_on_one_task(
    host, monkeypatch
):
    """MCP's AnyIO task groups must be entered and exited by the same task."""
    import anyio
    from mcp import ClientSession

    from nahida_bot.plugins.mcp.connection import MCPServerConnection

    read_tx, read_rx = anyio.create_memory_object_stream(8)
    write_tx, write_rx = anyio.create_memory_object_stream(8)
    monkeypatch.setattr(
        MCPServerConnection,
        "_open_transport",
        AsyncMock(return_value=(read_rx, write_tx)),
    )
    monkeypatch.setattr(ClientSession, "initialize", AsyncMock())
    monkeypatch.setattr(
        ClientSession,
        "list_tools",
        AsyncMock(return_value=SimpleNamespace(tools=[], nextCursor=None)),
    )
    close = ClientSession.__aexit__
    failures = []
    closed = []

    async def observe(session, *args):
        try:
            result = await close(session, *args)
        except Exception as exc:
            failures.append(str(exc))
            raise
        closed.append(session)
        return result

    monkeypatch.setattr(ClientSession, "__aexit__", observe)
    async with read_tx, read_rx, write_tx, write_rx:
        plugin = await _enable(
            host,
            "mcp",
            servers={
                "fixture": {"transport": "sse", "url": "https://mock.invalid/sse"}
            },
        )
        assert plugin._connections["fixture"].is_connected
        await host.manager.disable("mcp")
    assert not failures, failures
    assert len(closed) == 1


@pytest.mark.parametrize("host", ["rust"], indirect=True)
@pytest.mark.parametrize("cancel", [False, True])
async def test_mcp_listing_failure_or_cancel_does_not_keep_an_unpublished_connection(
    host, monkeypatch, cancel
):
    from nahida_bot.plugins.mcp.config import MCPServerConfig

    started = asyncio.Event()

    async def listing():
        started.set()
        if cancel:
            await asyncio.Event().wait()
        raise RuntimeError("offline discovery interrupted")

    connection = SimpleNamespace(
        server_key="mock",
        is_connected=True,
        connect=AsyncMock(),
        list_tools=listing,
        disconnect=AsyncMock(),
    )
    monkeypatch.setattr(
        "nahida_bot.plugins.mcp.plugin.MCPServerConnection", lambda *args: connection
    )
    plugin = await _enable(
        host, "mcp", allowed_dynamic_url_prefixes=["https://mock.invalid/"]
    )
    config = MCPServerConfig(transport="sse", url="https://mock.invalid/demo")
    before = host.manager.catalog_status["version"]
    adding = asyncio.create_task(plugin.add_server("mock", config))
    try:
        await asyncio.wait_for(started.wait(), 2)
        if cancel:
            adding.cancel()
            with pytest.raises(asyncio.CancelledError):
                await adding
        else:
            result = await adding
            assert result["status"] == "connect_failed"
        assert host.manager.catalog_status["version"] == before
        assert "mock" not in plugin._connections
        connection.disconnect.assert_awaited_once()
    finally:
        if not adding.done():
            adding.cancel()
        await asyncio.gather(adding, return_exceptions=True)


@pytest.mark.parametrize("host", ["rust"], indirect=True)
async def test_mcp_uncertain_cleanup_prevents_another_owner(host, monkeypatch):
    from nahida_bot.core.exceptions import PluginStateError
    from tests.test_mcp_plugin import _make_mcp_tool

    candidate = SimpleNamespace(
        server_key="mock",
        connect=AsyncMock(),
        list_tools=AsyncMock(return_value=[_make_mcp_tool("example")]),
        disconnect=AsyncMock(side_effect=RuntimeError("cleanup uncertain")),
    )
    monkeypatch.setattr(
        "nahida_bot.plugins.mcp.plugin.MCPServerConnection", lambda *args: candidate
    )
    # Use a separate manager whose final state is intentionally quarantined.
    manager = PluginManager(
        host.bus,
        plugin_backend="rust",
        channel_registry=ChannelRegistry(),
        plugin_data_repo=host.data,
        task_manager=host.tasks,
    )
    await manager.discover([ROOT / "plugins" / "mcp"])
    manager.apply_config(
        "mcp",
        {"servers": {"mock": {"transport": "sse", "url": "https://mock.invalid/"}}},
    )
    try:
        await manager.enable("mcp")
        assert manager.tool_registry.get("mock__example")
        with pytest.raises(PluginStateError, match="restart"):
            await manager.reload("mcp")
        assert manager.catalog_status["restart_required"] == 1
        assert manager.catalog_status["active"] == manager.catalog_status["calls"] == 0
        assert not manager.tool_registry.all()
        with pytest.raises(PluginStateError, match="restart"):
            await manager.enable("mcp")
        candidate.connect.assert_awaited_once()
        candidate.disconnect.assert_awaited_once()
    finally:
        await manager.shutdown_all()


@pytest.mark.parametrize("switched", [False, True])
async def test_joiner_monitor_discards_old_batch_after_session_switch(host, switched):
    import time
    from dataclasses import replace
    from nahida_bot.plugins.conversation_joiner.plugin import _PendingRequest
    from tests.test_conversation_joiner_plugin import _event

    plugin = await _enable(host, "conversation_joiner", engagement={"enabled": True})
    chat = "test:group:g1"
    session = chat + ":abc12345"
    router = host.bus.context.app.message_router
    router.get_active_session_id = lambda address: (
        chat + ":fed12345" if switched else session
    )
    router.get_session_run_status = lambda _: {"updated_message_ids": ["m1"]}
    state = plugin._sm.get_state(chat)
    state.state = "engaged"
    first = _event().payload.message
    now = time.monotonic()
    plugin._pending_requests[chat] = _PendingRequest(
        now,
        session,
        "m1",
        (first, replace(first, message_id="m2")),
        now,
        state.episode_id,
    )
    plugin._reschedule_flush = Mock()
    await plugin._monitor_agent_run(chat, session, 0, 0)
    assert chat not in plugin._pending_requests
    if switched:
        plugin._reschedule_flush.assert_not_called()
        assert plugin._sm.get_batch(chat) is None
    else:
        plugin._reschedule_flush.assert_called_once()
        assert [m.message_id for m in plugin._sm.get_batch(chat).messages] == ["m2"]


@pytest.mark.parametrize("host", ["rust"], indirect=True)
@pytest.mark.parametrize("concurrent", ["plugin", "second-server"])
async def test_mcp_list_publishes_after_unrelated_catalog_change(
    host, monkeypatch, concurrent
):
    from nahida_bot.plugins.mcp.config import MCPServerConfig
    from tests.test_mcp_plugin import _make_mcp_tool

    entered, release = asyncio.Event(), asyncio.Event()

    async def listing():
        entered.set()
        await release.wait()
        return [_make_mcp_tool("first")]

    connections = {
        key: SimpleNamespace(
            server_key=key,
            is_connected=True,
            connect=AsyncMock(),
            disconnect=AsyncMock(),
            list_tools=listing
            if key == "slow"
            else AsyncMock(return_value=[_make_mcp_tool("second")]),
        )
        for key in ("slow", "fast")
    }
    monkeypatch.setattr(
        "nahida_bot.plugins.mcp.plugin.MCPServerConnection",
        lambda key, _: connections[key],
    )
    plugin = await _enable(
        host, "mcp", allowed_dynamic_url_prefixes=["https://mock.invalid/"]
    )
    config = MCPServerConfig(transport="sse", url="https://mock.invalid/demo")
    installing = asyncio.create_task(plugin.add_server("slow", config))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        before = plugin.api.catalog_version
        if concurrent == "plugin":
            await _enable(host, "todo")
        else:
            assert (await plugin.add_server("fast", config))["status"] == "connected"
        assert plugin.api.catalog_version > before
    finally:
        release.set()
        result = await installing
    assert result["status"] == "connected"
    assert host.manager.tool_registry.get("slow__first")
    assert host.manager.tool_registry.get(
        "todo_list" if concurrent == "plugin" else "fast__second"
    )
    connections["slow"].connect.assert_awaited_once()
    connections["slow"].disconnect.assert_not_called()
    await host.manager.disable("mcp")
    connections["slow"].disconnect.assert_awaited_once()


async def test_mcp_drain_waits_for_each_close_even_after_observer_cancellation(
    host, monkeypatch
):
    plugin = await _enable(host, "mcp")
    waiting = asyncio.Event()
    release = asyncio.Event()

    old_task = None

    async def disconnect():
        nonlocal old_task
        old_task = asyncio.current_task()
        waiting.set()
        await release.wait()

    prior = SimpleNamespace(disconnect=disconnect)
    next_connection = SimpleNamespace(disconnect=AsyncMock())
    plugin._connections["same"] = prior
    retiring = asyncio.create_task(plugin._disconnect_and_unregister("same"))
    await asyncio.wait_for(waiting.wait(), 2)
    retiring.cancel()
    with pytest.raises(asyncio.CancelledError):
        await retiring
    # Exercise overlapping retirement of two distinct connections for one key.
    plugin._pending["same"] = next_connection
    waiting_for = []
    shield = asyncio.shield

    def observe(task):
        waiting_for.append(task)
        return shield(task)

    monkeypatch.setattr(asyncio, "shield", observe)
    draining = asyncio.create_task(plugin.on_unload())
    try:
        async with asyncio.timeout(2):
            while not next_connection.disconnect.await_count:
                await asyncio.sleep(0)
        assert old_task is not None and old_task in waiting_for
        assert not draining.done()
    finally:
        release.set()
        await asyncio.wait_for(draining, 2)
    assert not plugin._closing
