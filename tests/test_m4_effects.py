"""D2: a channel's actual receive log is independent of our SQLite evidence."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from nahida_bot.core.channel_registry import ChannelRegistry
from nahida_bot.core.events import MessageSent
from nahida_bot.core.outbound import DeliveryError, send_channel_message
from nahida_bot.core.task_runtime.effects import Effect, EffectUnconfirmed
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.coordination import CoordinationStore
from nahida_bot.gateway.app import WebAPIApp
from nahida_bot.plugins.base import OutboundMessage
from tests.test_message_router import _MockAgentLoop, _make_router
from tests.test_pending_message_batch import _finish_runs, _message, _publish
from tests.test_webapi import _make_mock_app


@pytest.fixture
async def env(tmp_path):
    db = DatabaseEngine(tmp_path / "effects.db")
    await db.initialize()
    registry = ChannelRegistry()
    registry.coordination_store = CoordinationStore(db)
    try:
        yield db, registry
    finally:
        await db.close()


def _op():
    return Effect("test", "operation", "fingerprint")


async def test_lost_platform_ack_remains_unconfirmed_after_restart(env):
    db, registry = env
    received = []

    async def send(target, message):
        received.append(message.text)
        raise TimeoutError("platform consumed message before disconnect")

    registry.register(SimpleNamespace(channel_id="test", send_message=send))

    async def dispatch():
        return await send_channel_message(
            registry,
            "test",
            "one",
            OutboundMessage(text="private body"),
            operation=_op(),
        )

    with pytest.raises(TimeoutError):
        await dispatch()
    await db.close()
    await db.initialize()
    registry.coordination_store = CoordinationStore(db)
    await registry.coordination_store.recover_pending()
    with pytest.raises(EffectUnconfirmed):
        await dispatch()
    assert received == ["private body"]
    rows = await db.fetch_all("SELECT * FROM coordination_effects")
    assert len(rows) == 1 and rows[0]["state"] == "unknown"
    assert "private body" not in str(dict(rows[0]))


async def test_concurrent_send_then_replay_publishes_and_cleans_once(env):
    _, registry = env
    started, release = asyncio.Event(), asyncio.Event()

    async def send(target, message):
        started.set()
        await release.wait()
        return "ack-1"

    channel = SimpleNamespace(
        channel_id="test", send_message=AsyncMock(side_effect=send)
    )
    registry.register(channel)
    bus, cleanup = SimpleNamespace(publish=AsyncMock()), AsyncMock()

    async def dispatch():
        return await send_channel_message(
            registry,
            "test",
            "one",
            OutboundMessage(text="body"),
            operation=_op(),
            event_bus=bus,
            cleanup=cleanup,
        )

    async with asyncio.timeout(5):
        first = asyncio.create_task(dispatch())
        try:
            await started.wait()
            with pytest.raises(EffectUnconfirmed):
                await dispatch()
        finally:
            release.set()
            assert await first == "ack-1"
    assert await dispatch() == "ack-1"
    assert channel.send_message.await_count == 1 and cleanup.await_count == 1
    assert (
        sum(isinstance(c.args[0], MessageSent) for c in bus.publish.await_args_list)
        == 1
    )


async def test_channel_reloaded_during_hook_never_uses_old_grant(env):
    _, registry = env
    service = SimpleNamespace(
        channel_id="test", send_message=AsyncMock(return_value="ok")
    )
    registry.register(service)

    async def reload(_):
        registry.unregister("test")
        registry.register(service)

    with pytest.raises(DeliveryError, match="changed"):
        await send_channel_message(
            registry,
            "test",
            "one",
            OutboundMessage(text="hello"),
            event_bus=SimpleNamespace(publish=reload),
            operation=_op(),
        )
    service.send_message.assert_not_awaited()
    assert (
        await send_channel_message(
            registry, "test", "one", OutboundMessage(text="hello"), operation=_op()
        )
        == "ok"
    )


async def test_input_dedup_uses_original_message_not_text_or_session(env):
    db, _ = env
    agent = _MockAgentLoop()
    router, bus, channels, _ = _make_router(agent=agent)
    channels.coordination_store = CoordinationStore(db)
    await router.start()
    try:
        first = _message("stable-1", "same text")
        await _publish(bus, first)
        await _finish_runs(router)
        await _publish(bus, first)
        await _finish_runs(router)
        await _publish(bus, _message("stable-2", "same text"))
        await _finish_runs(router)
        assert len(agent.calls) == len(channels.get("test").sent) == 2
    finally:
        await router.stop()
        await bus.shutdown(timeout=2)


async def test_webapi_idempotency_survives_reopen_and_rejects_rebinding(env):
    db, registry = env
    app = _make_mock_app(auth_token="mock-operator")
    app.message_router = SimpleNamespace(get_active_session_id=lambda _: "s1")
    app.channel_registry = registry
    channel = SimpleNamespace(
        channel_id="test", send_message=AsyncMock(return_value="saved-receipt")
    )
    registry.register(channel)
    api = WebAPIApp(
        application=app, host="127.0.0.1", port=6185, auth_token="mock-operator"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.fastapi_app), base_url="http://local"
    ) as client:
        body = {"target": "test:private:c1", "text": "hello"}
        headers = {"Idempotency-Key": "stable"}
        assert (
            await client.post("/api/send", headers=headers, json=body)
        ).status_code in (401, 403)
        headers["Authorization"] = "Bearer mock-operator"
        first = await client.post("/api/send", headers=headers, json=body)
        assert (
            first.status_code == 200 and first.json()["message_id"] == "saved-receipt"
        )
        await db.close()
        await db.initialize()
        replay = await client.post("/api/send", headers=headers, json=body)
        assert replay.json() == first.json()
        for change in ({"text": "different"}, {"target": "test:group:c2"}):
            assert (
                await client.post("/api/send", headers=headers, json=body | change)
            ).status_code == 409
    channel.send_message.assert_awaited_once()


@pytest.fixture
def gateway_actions(env):
    from nahida_bot.core.task_runtime.native_lane import require_native
    from nahida_bot.gateway.coordination import GatewayActions
    import os

    try:
        native = require_native()
    except RuntimeError:
        if os.getenv("NAHIDA_REQUIRE_M4") == "1":
            raise
        pytest.skip("M4 wheel not built")
    return GatewayActions(env[1].coordination_store, native.PermitPool(2))


async def test_admin_write_requires_auth_and_single_dispatch(env, gateway_actions):
    from nahida_bot.core.task_runtime.native_lane import require_native

    db, registry = env
    app = _make_mock_app(auth_token="mock-operator")
    app.coordination_store = registry.coordination_store
    app._coordinator_native = require_native()
    app.scheduler_service = SimpleNamespace(cancel_job=AsyncMock(return_value=True))
    api = WebAPIApp(application=app, auth_token="mock-operator")
    headers = {"Idempotency-Key": "one-secret-intent"}
    path = "/api/cron/one-private-job/cancel"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.fastapi_app), base_url="http://local"
    ) as client:
        assert (await client.post(path, headers=headers)).status_code == 401
        assert await db.fetch_one("SELECT 1 FROM coordination_effects") is None
        headers["Authorization"] = "Bearer mock-operator"
        responses = await asyncio.gather(
            *(client.post(path, headers=headers) for _ in range(3))
        )
        assert sorted(r.status_code for r in responses) == [200, 409, 409]
        assert (
            await client.post("/api/cron/two/cancel", headers=headers)
        ).status_code == 409
        assert (
            await client.post(path, headers=headers | {"Idempotency-Key": " "})
        ).status_code == 422
    app.scheduler_service.cancel_job.assert_awaited_once_with("one-private-job")
    rows = [
        dict(row) for row in await db.fetch_all("SELECT * FROM coordination_effects")
    ]
    assert len(rows) == 1 and rows[0]["receipt"] == "handler_returned"
    assert "private-job" not in str(rows) and "secret-intent" not in str(rows)
    assert api.fastapi_app.state.write_actions.pool.snapshot == (256, 0, 0)


@pytest.mark.parametrize("mode", ["success", "replace", "bad_ack", "timeout"])
async def test_node_delivery_receipts_and_session_fence(
    env, gateway_actions, monkeypatch, mode
):
    from nahida_bot.gateway.services.node_invoker import NodeInvoker
    from nahida_bot.gateway.services.node_registry import NodeRegistry
    from nahida_bot.gateway.node_protocol.schemas import build_response
    from tests.test_node_invoker import _make_registered_session

    db, registry = env[0], NodeRegistry()
    invoker = NodeInvoker(registry, actions=gateway_actions)
    received = []
    capability = "desktop.notification.deliver"

    async def receive(envelope, timeout):
        received.append(envelope.id)
        if mode == "timeout":
            raise TimeoutError
        ack = "other" if mode == "bad_ack" else envelope.id
        return build_response(ack, ok=True, payload={"status": "accepted"})

    def connect():
        node = _make_registered_session(
            registry, node_id="node", capabilities=[capability], request_handler=receive
        )
        node.actor_account_key = "actor"

    connect()
    if mode == "replace":
        begin = gateway_actions.store.begin_effect

        async def replace(**kwargs):
            result = await begin(**kwargs)
            connect()
            return result

        monkeypatch.setattr(gateway_actions.store, "begin_effect", replace)
    for _ in range(2):
        response = await invoker.invoke(
            capability=capability,
            node_id="node",
            arguments={"notification_id": "secret-id", "body": "private-body"},
        )
        assert response.ok == (mode == "success")
    assert len(received) == int(mode != "replace")
    rows = [
        dict(row) for row in await db.fetch_all("SELECT * FROM coordination_effects")
    ]
    assert len(rows) == 1
    assert rows[0]["state"] == {"replace": "unstarted", "success": "confirmed"}.get(
        mode, "unknown"
    )
    assert "private-body" not in str(rows) and "secret-id" not in str(rows)
    assert gateway_actions.pool.snapshot == (2, 0, 0)


async def test_one_way_node_event_only_attests_socket_write(env, gateway_actions):
    from nahida_bot.gateway.services.node_event_bridge import NodeEventBridge
    from nahida_bot.gateway.services.node_registry import NodeRegistry
    from nahida_bot.gateway.node_protocol.schemas import build_event
    from nahida_bot.gateway.coordination import DispatchRejected
    from tests.test_node_invoker import _make_registered_session

    registry = NodeRegistry()
    node = _make_registered_session(
        registry, node_id="desk", capabilities=[], request_handler=None
    )
    node.send = AsyncMock()
    node.credential_id = "new-credential"
    bridge = NodeEventBridge(SimpleNamespace(), registry, actions=gateway_actions)
    envelope = build_event("agent.message.completed", payload={"text": "secret"})
    with pytest.raises(DispatchRejected):
        await bridge._send_event(
            node, envelope, SimpleNamespace(credential_id="previous-credential")
        )
    await bridge._send_event(
        node, envelope, SimpleNamespace(credential_id=node.credential_id)
    )
    node.send.assert_awaited_once()
    row = await env[0].fetch_one("SELECT receipt FROM coordination_effects")
    assert row["receipt"] == "socket_write"
