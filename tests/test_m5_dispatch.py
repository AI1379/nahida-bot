"""M5 call reservation and M4 dispatch must agree on whether a handler started."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from nahida_bot_sdk import OutboundMessage

from nahida_bot.agent.providers import ToolCall
from nahida_bot.core.context import AgentRunContext, current_agent_run
from nahida_bot.core.outbound import send_channel_message
from nahida_bot.core.router import MessageRouter
from nahida_bot.core.task_runtime.effects import Effect
from nahida_bot.core.task_runtime.permits import dispatch_context, tool_slot
from nahida_bot.db.repositories.coordination import CoordinationStore
from nahida_bot.plugins.tool_executor import RegistryToolExecutor
from tests import test_m5_catalog
from tests.test_m5_catalog import make_plugin, require_m5
from tests.test_m5_edges import ALICE, CHAT, acting, identity, load

host = test_m5_catalog.host


@pytest.fixture
async def binding(host, tmp_path):
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            channel_id = "wire"
            async def on_load(self):
                self.entered=[]
                self.api.register_channel(self)
                self.api.register_tool("work","test",{},self.work)
            async def handle_inbound_event(self, event):
                pass
            async def send_message(self, target, message):
                self.entered.append("send")
                return "received"
            async def work(self, fail=False):
                self.entered.append("work")
                if fail:
                    raise PermissionError("inside handler")
                return "ok"
            @register_command("run")
            async def command(self, **kwargs):
                self.entered.append("command")
                return "ok"
    """,
    )
    db = host._plugin_data_repo._engine
    channels = host._channel_registry
    store = channels.coordination_store = CoordinationStore(db)
    pool = channels.delivery_permits = host.command_registry.permits = (
        require_m5().PermitPool(1)
    )
    executor = RegistryToolExecutor(
        host.tool_registry, permit_pool=pool, coordination_store=store
    )
    return SimpleNamespace(
        plugin=plugin,
        pool=pool,
        channels=channels,
        db=db,
        executor=executor,
        store=store,
    )


@contextmanager
def occupied(host, binding):
    # Saturate the real catalog independently of the single free M4 permit.
    engine = host.catalog.core
    lease = binding.plugin.api._calls.lease
    ref = host.catalog.reference("tool", "work")
    handles = []
    try:
        for _ in range(8192):
            handles.append(engine.open_call(lease, ref, "", 0))
        assert host.catalog_status["calls"] == 8192
        yield
    finally:
        for handle in handles:
            engine.close_call(handle)


async def _invoke(binding, *, fail=False):
    call = ToolCall("one", "work", {"fail": fail})
    token = current_agent_run.set(AgentRunContext("run", CHAT, CHAT, task_id="job"))
    try:
        with (
            acting(identity(ALICE)),
            dispatch_context(None, 4, ALICE, CHAT, None, [call]),
            binding.executor.batch_scope(),
            tool_slot(1, 1),
        ):
            return await binding.executor.execute(call)
    finally:
        current_agent_run.reset(token)


async def _unstarted(host, binding):
    assert not binding.plugin.entered
    assert host.catalog_status["calls"] == 0
    assert binding.pool.snapshot == (1, 0, 0)
    assert await binding.store.pending_counts() == {"dispatching": 0, "unknown": 0}
    rows = await binding.db.fetch_all("SELECT state FROM coordination_effects")
    assert [r["state"] for r in rows] == ["unstarted"]


async def test_saturated_plugin_catalog_does_not_consume_tool_attempt(host, binding):
    with occupied(host, binding):
        result = await _invoke(binding)
    assert result.error_code == "invocation_capacity"
    await _unstarted(host, binding)
    assert (await _invoke(binding)).output == "ok"
    assert binding.plugin.entered == ["work"]


@pytest.mark.parametrize("kind", ["command", "channel"])
async def test_capacity_before_command_or_delivery_is_not_unknown(host, binding, kind):
    async def dispatch():
        if kind == "channel":
            return await send_channel_message(
                binding.channels,
                "wire",
                "room",
                OutboundMessage(text="test"),
                operation=Effect("m5", "send", "same"),
            )
        router = SimpleNamespace(
            _commands=host.command_registry,
            _channels=binding.channels,
            _config=SimpleNamespace(command_timeout_seconds=5),
        )
        return await MessageRouter._execute_command(
            router,
            entry=host.command_registry.get("run"),
            args="",
            inbound=SimpleNamespace(platform="wire", chat_id="room", message_id="cmd"),
            session_id=CHAT,
        )

    with occupied(host, binding), pytest.raises(BlockingIOError):
        await dispatch()
    await _unstarted(host, binding)
    assert await dispatch() == ("received" if kind == "channel" else "ok")
    assert binding.plugin.entered == (["send"] if kind == "channel" else ["command"])


async def test_revoke_while_queuing_tool_yields_denied_without_admission(
    host, binding, monkeypatch
):
    api = binding.plugin.api
    track = api._calls.track

    def retire(task):
        track(task)
        assert api.unregister_tool("work")

    monkeypatch.setattr(api._calls, "track", retire)
    result = await _invoke(binding)
    assert result.error_code == "not_authorized"
    await _unstarted(host, binding)


async def test_permission_error_after_dispatch_keeps_uncertain_effect(host, binding):
    with pytest.raises(PermissionError, match="inside handler"):
        await _invoke(binding, fail=True)
    assert binding.plugin.entered == ["work"]
    assert await binding.store.pending_counts() == {"dispatching": 0, "unknown": 1}
    assert (await _invoke(binding, fail=True)).error_code == "operation_not_replayable"
    assert binding.plugin.entered == ["work"]


async def test_channel_admission_uses_the_sending_plugins_identity(
    host, binding, tmp_path
):
    make_plugin(
        tmp_path,
        "sender",
        """
        from nahida_bot_sdk import OutboundMessage
        class Example(Plugin):
            async def on_load(self):
                self.api.register_tool("notify","test",{},self.notify)
            async def notify(self):
                return await self.api.send_message("room",OutboundMessage(text="ok"),channel="wire")
    """,
    )
    await host.discover([tmp_path])
    await host.enable("sender")
    with acting(identity(ALICE)):
        assert await host.tool_registry.get("notify").handler() == "received"
    assert binding.plugin.entered == ["send"]
    assert binding.pool.snapshot == (1, 0, 0)
    assert await binding.store.pending_counts() == {"dispatching": 0, "unknown": 0}


async def test_stale_snapshot_without_m4_permits_returns_a_structured_denial(
    host, binding
):
    executor = RegistryToolExecutor(host.tool_registry)
    with executor.batch_scope():
        assert binding.plugin.api.unregister_tool("work")
        result = await executor.execute(ToolCall("id", "work", {}))
    assert result.error_code == "not_authorized"
    assert not binding.plugin.entered and host.catalog_status["calls"] == 0
