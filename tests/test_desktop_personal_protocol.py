"""Authenticated state transport and service calls must not trust client identity."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nahida_bot.gateway.node_protocol.dispatcher import NodeDispatcher
from nahida_bot.gateway.node_protocol.plugin_handlers import register_plugin_handlers
from nahida_bot.gateway.node_protocol.schemas import (
    NodeCapability,
    build_request as protocol_request,
)
from nahida_bot.gateway.node_protocol.sessions import NodeSession, NodeSessionState
from nahida_bot.gateway.services.desktop_delivery import DesktopDeliveryService
from nahida_bot.gateway.services.node_registry import NodeRegistry
from nahida_bot.plugins.manager import PluginState
from nahida_bot.plugins.services import PluginServiceRegistry, ServiceEntry
from nahida_bot_sdk.services import PluginServiceContext


def build_request(method, request_id, payload):
    return protocol_request(method, request_id=request_id, payload=payload)


async def test_node_context_is_sequenced_and_scoped_to_connection():
    session = NodeSession("session", "pc", state=NodeSessionState.ONLINE)
    dispatcher = NodeDispatcher(session)
    register_plugin_handlers(dispatcher, None)
    result = await dispatcher.handle_inbound(
        build_request("node.context.update", "1", {"sequence": 2, "locked": True})
    )
    assert result.ok
    stamp = session.context_received_at
    await dispatcher.handle_inbound(
        build_request("node.context.update", "2", {"sequence": 1, "locked": False})
    )
    assert session.context_state["locked"] is True
    assert session.context_received_at == stamp
    result = await dispatcher.handle_inbound(
        build_request(
            "node.context.update", "3", {"sequence": 3, "actor_account_key": "other"}
        )
    )
    assert not result.ok


async def test_plugin_call_uses_authenticated_actor_and_desktop_allowlist():
    registry = PluginServiceRegistry()
    handler = AsyncMock(return_value={"ok": True})
    registry.register(ServiceEntry("example", "v1", handler, desktop=True))
    registry.register(ServiceEntry("host", "private", handler))
    session = NodeSession(
        "session",
        "pc",
        state=NodeSessionState.ONLINE,
        actor_account_key="milky:user:123",
    )
    dispatcher = NodeDispatcher(session)
    register_plugin_handlers(dispatcher, registry)
    result = await dispatcher.handle_inbound(
        build_request(
            "plugin.service.call", "1", {"service": "example:v1", "operation": "list"}
        )
    )
    assert result.ok
    assert handler.call_args.args[2].actor_account_key == "milky:user:123"
    assert handler.call_args.args[2].node_id == "pc"
    assert not (
        await dispatcher.handle_inbound(
            build_request(
                "plugin.service.call",
                "2",
                {"service": "host:private", "operation": "send"},
            )
        )
    ).ok
    session.actor_account_key = ""
    assert not (
        await dispatcher.handle_inbound(
            build_request(
                "plugin.service.call",
                "3",
                {"service": "example:v1", "operation": "list"},
            )
        )
    ).ok


async def test_transport_filters_other_actors_and_expired_context():
    nodes = NodeRegistry()
    for name, actor in (("pc", "milky:user:123"), ("other-pc", "milky:user:456")):
        session = NodeSession("", name, actor_account_key=actor)
        nodes.register_session(
            session,
            node_id=name,
            display_name=name,
            node_type="desktop",
            capabilities=[NodeCapability(name="desktop.notification.deliver")],
            metadata={},
        )
        session.context_state = {"sequence": 1, "locked": False, "activity": "active"}
        session.context_received_at = time.monotonic() - 100
    invoker = SimpleNamespace(invoke=AsyncMock())
    service = DesktopDeliveryService(nodes, invoker)
    context = PluginServiceContext(
        "milky:user:123", caller_plugin_id="notification-router"
    )
    result = await service.handle("endpoints", {}, context)
    assert result == {"endpoints": [{"node_id": "pc", "state": {}, "fresh": False}]}
    result = await service.handle(
        "deliver",
        {
            "node_id": "other-pc",
            "notification_id": "id",
            "title": "today",
            "body": "private",
        },
        context,
    )
    assert not result["ok"]
    invoker.invoke.assert_not_called()


async def test_plugin_page_fetch_validates_target_and_enabled_state(tmp_path):
    plugin_dir = tmp_path / "demo"
    plugin_dir.mkdir()
    (plugin_dir / "desktop.html").write_text("<main>desktop</main>", encoding="utf-8")
    (plugin_dir / "admin.html").write_text("<main>admin</main>", encoding="utf-8")
    (tmp_path / "escape.html").write_text("<main>escape</main>", encoding="utf-8")

    record = SimpleNamespace(
        state=PluginState.ENABLED,
        plugin_dir=plugin_dir,
        manifest=SimpleNamespace(
            id="demo.plugin",
            name="Demo Plugin",
            contributes=SimpleNamespace(
                pages=[
                    SimpleNamespace(
                        id="main",
                        target="desktop.main",
                        entry="desktop.html",
                        title="Demo Main",
                    ),
                    SimpleNamespace(
                        id="admin",
                        target="webui.admin",
                        entry="admin.html",
                        title="Admin",
                    ),
                    SimpleNamespace(
                        id="escape",
                        target="desktop.main",
                        entry="../escape.html",
                        title="Escape",
                    ),
                ]
            ),
        ),
    )
    manager = SimpleNamespace(
        get_record=lambda plugin_id: record if plugin_id == "demo.plugin" else None
    )
    session = NodeSession(
        "session",
        "pc",
        node_type="desktop",
        state=NodeSessionState.ONLINE,
        actor_account_key="milky:user:123",
    )
    dispatcher = NodeDispatcher(session)
    register_plugin_handlers(dispatcher, None, manager)

    ok_result = await dispatcher.handle_inbound(
        build_request(
            "plugin.page.fetch",
            "1",
            {"plugin_id": "demo.plugin", "page_id": "main"},
        )
    )
    assert ok_result.ok
    assert ok_result.payload["html"] == "<main>desktop</main>"
    for request_id, content, reason in (
        ("large", b"x" * (1024 * 1024 + 1), "1 MiB"),
        ("encoding", b"\xff", "UTF-8"),
    ):
        (plugin_dir / "desktop.html").write_bytes(content)
        result = await dispatcher.handle_inbound(
            build_request(
                "plugin.page.fetch",
                request_id,
                {"plugin_id": "demo.plugin", "page_id": "main"},
            )
        )
        assert not result.ok and result.error is not None
        assert result.error.code == "plugin_page_error"
        assert reason in result.error.message
    (plugin_dir / "desktop.html").write_bytes(b"<main>desktop</main>")
    assert ok_result.payload["target"] == "desktop.main"

    admin_result = await dispatcher.handle_inbound(
        build_request(
            "plugin.page.fetch",
            "2",
            {"plugin_id": "demo.plugin", "page_id": "admin"},
        )
    )
    assert not admin_result.ok
    assert admin_result.error is not None
    assert admin_result.error.code == "plugin_page_error"

    escape_result = await dispatcher.handle_inbound(
        build_request(
            "plugin.page.fetch",
            "3",
            {"plugin_id": "demo.plugin", "page_id": "escape"},
        )
    )
    assert not escape_result.ok

    record.state = PluginState.DISABLED
    disabled_result = await dispatcher.handle_inbound(
        build_request(
            "plugin.page.fetch",
            "4",
            {"plugin_id": "demo.plugin", "page_id": "main"},
        )
    )
    assert not disabled_result.ok

    record.state = PluginState.ENABLED
    session.node_type = "mobile"
    wrong_node_result = await dispatcher.handle_inbound(
        build_request(
            "plugin.page.fetch",
            "5",
            {"plugin_id": "demo.plugin", "page_id": "main"},
        )
    )
    assert not wrong_node_result.ok
