"""M5 callback scheduling races, tested through the actual Rust catalog."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from nahida_bot_sdk import OutboundMessage

from nahida_bot.agent.providers import ToolCall
from nahida_bot.agent.providers.registry import create_provider
from nahida_bot.core.app import Application
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.context import SessionContext, current_session
from nahida_bot.core.exceptions import PluginLoadError
from nahida_bot.core.outbound import send_channel_message
from nahida_bot.core.task_runtime.effects import Effect, digest
from nahida_bot.core.task_runtime.permits import dispatch_context
from nahida_bot.core.task_runtime.slices import SessionLane, WorkItem
from nahida_bot.db.repositories.coordination import CoordinationStore
from nahida_bot.gateway.routes.kb import _require_kb_plugin
from nahida_bot.plugins.api_bridge import RealBotAPI
from nahida_bot.plugins.manager import PluginState
from nahida_bot.plugins.tool_executor import RegistryToolExecutor
from tests import test_m5_catalog
from tests.test_m5_catalog import make_plugin, require_m5

host = test_m5_catalog.host

CHAT = "test:group:room"
ALICE = "test:user:alice"
BOB = "test:user:bob"


def identity(actor):
    return SessionContext(
        "test",
        "room",
        CHAT,
        authenticated_account_key=actor,
        chat_address=ChatAddress.parse(CHAT),
    )


@contextmanager
def acting(session):
    token = current_session.set(session)
    try:
        yield
    finally:
        current_session.reset(token)


async def load(host, tmp_path, code, **overrides):
    make_plugin(tmp_path, "sample", code, **overrides)
    await host.discover([tmp_path])
    await host.enable("sample")
    record = host.get_record("sample")
    assert record.state == PluginState.ENABLED, record.error_message
    return record.instance


@pytest.mark.parametrize("same_session", [False, True])
async def test_deferred_sdk_write_cannot_change_its_originating_call(
    host, tmp_path, same_session
):
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            @register_command("capture")
            async def capture(self):
                self.pending = self.api.plugin_data_set("captured", self.api.actor_account_key)
            @register_command("consume")
            async def consume(self):
                await self.pending
    """,
    )
    session = identity(ALICE)
    with acting(session):
        await host.command_registry.get("capture").handler()
    assert host.catalog_status["calls"] == 0
    try:
        # Even reusing the exact same SessionContext cannot resurrect a call.
        with acting(session if same_session else identity(BOB)):
            with pytest.raises(PermissionError):
                await host.command_registry.get("consume").handler()
    finally:
        plugin.pending.close()
    assert await plugin.api.plugin_data_get("captured") is None
    assert host.catalog_status["calls"] == 0


@pytest.mark.parametrize(
    "method,args,kwargs",
    [
        ("clear_session", ("other-session",), {}),
        ("set_session_model", ("other-session", "model"), {}),
        ("update_runtime_settings", ("other-session", {}), {}),
        ("start_new_session", (ChatAddress.parse("test:private:other"),), {}),
        ("get_session_info", ("other-session",), {}),
        ("read_chat_history", (), {"session_id": "other-session"}),
        ("search_chat_history", ("search",), {"chat_address": "test:private:other"}),
        ("search_chats", ("search",), {}),
        ("recall_cross_chat", ("search",), {"chat_address": "test:private:other"}),
        ("get_chat_names", (["test:private:other"],), {}),
    ],
)
async def test_bare_manifest_cannot_reach_foreign_session_operations(
    host, tmp_path, monkeypatch, method, args, kwargs
):
    plugin = await load(host, tmp_path, "class Example(Plugin): pass", permissions={})
    operation = AsyncMock()
    monkeypatch.setattr(RealBotAPI, method, operation)
    with acting(identity(ALICE)), pytest.raises(PermissionError):
        await getattr(plugin.api, method)(*args, **kwargs)
    operation.assert_not_awaited()


@pytest.mark.parametrize("mutation", ["none", "revision", "stop", "argument"])
async def test_m4_permit_is_checked_after_native_callback_task_is_scheduled(
    host, tmp_path, mutation
):
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            async def on_load(self):
                self.entered = []
                self.api.register_tool("deliver", "send", {}, self.deliver)
            async def deliver(self, payload):
                self.entered.append(payload["target"])
                return "ok"
    """,
    )
    pool = require_m5().PermitPool(1)
    executor = RegistryToolExecutor(host.tool_registry, permit_pool=pool)
    work = WorkItem(SessionLane(), ALICE, (), asyncio.Event())
    payload = {"target": "approved"}
    call = ToolCall("id", "deliver", {"payload": payload})

    def mutate():
        if mutation == "revision":
            work.revision += 1
        elif mutation == "stop":
            work.stop.set()
        elif mutation == "argument":
            payload["target"] = "rebound"

    with (
        acting(identity(ALICE)),
        dispatch_context(work, 0, ALICE, CHAT, None, [call]),
        executor.batch_scope(),
    ):
        # The callback hop is the only suspension before the handler. Force
        # the state change immediately after queuing and before actual entry.
        asyncio.get_running_loop().call_soon(mutate)
        result = await executor.execute(call)
    if mutation == "none":
        assert result.output == "ok"
        assert plugin.entered == ["approved"]
    else:
        assert result.error_code == "not_authorized"
        assert not plugin.entered
    assert host.catalog_status["calls"] == 0
    assert pool.snapshot == (1, 0, 0)


async def test_command_retired_between_child_return_and_observer_resume(host, tmp_path):
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            @register_command("retire")
            async def retire(self):
                self.stop = asyncio.create_task(self.disable())
                return "stale command reply"
    """,
    )
    plugin.disable = lambda: host.disable("sample")
    try:
        with pytest.raises(PermissionError):
            await host.command_registry.get("retire").handler()
    finally:
        await plugin.stop
    assert host.command_registry.get("retire") is None
    assert host.catalog_status["calls"] == 0


@pytest.mark.parametrize("operation", ["send_message", "download_media"])
async def test_retired_channel_only_preserves_ack_for_dispatched_send(
    host, tmp_path, operation
):
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            channel_id = "wire"
            async def on_load(self):
                self.entered = asyncio.Event()
                self.denied = False
                self.api.register_channel(self)
            async def handle_inbound_event(self, event):
                pass
            async def send_message(self, target, message):
                self.entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    try:
                        await self.api.plugin_data_set("delayed", "forbidden")
                    except PermissionError:
                        self.denied = True
                    return "accepted-before-stop"
            async def download_media(self, file_id):
                return await self.send_message(file_id, None)
    """,
    )
    channels = host._channel_registry
    channel = channels.get("wire")
    store = channels.coordination_store = CoordinationStore(
        host._plugin_data_repo._engine
    )
    pool = channels.delivery_permits = require_m5().PermitPool(1)
    effect = Effect("channel", "original", digest("payload"))
    if operation == "send_message":
        pending = send_channel_message(
            channels, "wire", "room", OutboundMessage(text="test"), operation=effect
        )
    else:
        pending = channel.download_media("file")
    task = asyncio.create_task(pending)
    try:
        await asyncio.wait_for(plugin.entered.wait(), 2)
        await host.disable("sample")
        if operation == "send_message":
            assert await task == "accepted-before-stop"
            record = await store.get_effect(
                scope=effect.scope,
                operation_id=effect.operation_id,
                fingerprint=effect.fingerprint,
            )
            assert (
                record.state == "confirmed" and record.receipt == "accepted-before-stop"
            )
        else:
            with pytest.raises(PermissionError):
                await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert (
        plugin.denied and await host._plugin_data_repo.get("sample", "delayed") is None
    )
    assert channels.get("wire") is None
    with pytest.raises(PermissionError):
        await channel.send_message("room", OutboundMessage(text="again"))
    assert host.catalog_status["calls"] == 0
    assert pool.snapshot == (1, 0, 0)
    assert await store.pending_counts() == {"dispatching": 0, "unknown": 0}


async def test_provider_instance_and_saved_method_are_fenced_after_disable(
    host, tmp_path
):
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            async def on_load(self):
                self.closes = self.calls = 0
                self.api.register_provider_type("m5-edge", lambda config: self)
            async def chat(self):
                self.calls += 1
                return "ok"
            async def close(self):
                self.closes += 1
    """,
        load_phase="pre-agent",
    )
    provider = create_provider("m5-edge")
    saved = provider.chat
    assert await saved() == "ok"
    await host.disable("sample")
    assert plugin.closes == 1
    with pytest.raises(PermissionError):
        await saved()
    with pytest.raises(PermissionError):
        await provider.chat()
    with pytest.raises(ValueError):
        create_provider("m5-edge")
    await provider.close()
    assert plugin.calls == plugin.closes == 1


async def test_kb_entrypoints_only_see_fully_active_generations(host):
    app = SimpleNamespace(plugin_manager=host)
    await host.discover([Path("nahida_bot/plugins/knowledge_base")])
    await host.load("knowledge_base")

    def unavailable():
        assert Application._kb_plugin_resolver(app) is None
        with pytest.raises(HTTPException) as exc:
            _require_kb_plugin(app)
        assert exc.value.status_code == 503

    unavailable()
    await host.enable("knowledge_base")
    kb = _require_kb_plugin(app)
    assert kb is Application._kb_plugin_resolver(app)
    entered = asyncio.Event()
    release = asyncio.Event()
    instance = host.get_record("knowledge_base").instance

    async def drain():
        entered.set()
        await release.wait()

    instance.on_disable = drain
    task = asyncio.create_task(host.disable("knowledge_base"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        unavailable()
        with pytest.raises(PermissionError):
            await kb.list_collection_summaries()
    finally:
        release.set()
        await task
    unavailable()


async def test_failed_deferred_setup_drains_new_tasks_and_allows_clean_enable(
    host, tmp_path
):
    source = """
        class Example(Plugin):
            async def on_load(self):
                self.api.spawn_task("owned", self.background())
                if self.manifest.config.get("break_activation"):
                    self.api.defer_until_active(self.fail)
            async def background(self):
                await asyncio.Event().wait()
            def fail(self):
                raise RuntimeError("deferred setup failed")
    """
    await load(host, tmp_path, source, permissions={})
    assert len(host._task_manager.list_tasks(owner="sample")) == 1
    host.apply_config("sample", {"break_activation": True})
    with pytest.raises(PluginLoadError):
        await host.reload("sample")
    assert not any(
        t.status == "running" for t in host._task_manager.list_tasks(owner="sample")
    )
    assert host.catalog_status["preparing"] == host.catalog_status["active"] == 0
    host.apply_config("sample", {"break_activation": False})
    await host.enable("sample")
    assert host.get_record("sample").state == PluginState.ENABLED
    assert (
        sum(
            t.status == "running" for t in host._task_manager.list_tasks(owner="sample")
        )
        == 1
    )


@pytest.mark.parametrize("started", [False, True], ids=["startup-error", "normal"])
async def test_application_fences_before_awaiting_plugin_task_shutdown(
    host, tmp_path, started
):
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            async def on_load(self):
                self.entered = asyncio.Event()
                self.draining = asyncio.Event()
                self.release = asyncio.Event()
                self.denied = False
                self.api.spawn_task("timer", self.timer())
            async def timer(self):
                self.entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    try:
                        await self.api.plugin_data_set("shutdown-write", 1)
                    except PermissionError:
                        self.denied = True
                    self.draining.set()
                    await self.release.wait()
    """,
    )
    await asyncio.wait_for(plugin.entered.wait(), 1)
    # Use the real Application.stop path, real catalog, TaskManager and SQL
    # store without initializing any other consumers or process supervisor.
    app = SimpleNamespace(
        _started=started,
        settings=SimpleNamespace(
            app_name="test",
            debug=False,
            agent_runtime=SimpleNamespace(plugin_backend="rust"),
        ),
        plugin_manager=host,
        task_manager=host._task_manager,
        event_bus=host._event_bus,
        webapi_service=None,
        scheduler_service=None,
        message_router=None,
        orchestration_service=None,
        process_supervisor=None,
        memory_postprocessor=None,
        exec_runner=SimpleNamespace(close=AsyncMock()),
        performance=SimpleNamespace(stop=AsyncMock()),
        _providers_to_close=[],
        _db_engine=None,
        _shutdown_event=asyncio.Event(),
    )
    stopping = asyncio.create_task(Application.stop(app))
    try:
        await asyncio.wait_for(plugin.draining.wait(), 2)
        assert not stopping.done()
        assert plugin.denied
        assert host.catalog_status["active"] == 0
        assert await host._plugin_data_repo.get("sample", "shutdown-write") is None
    finally:
        plugin.release.set()
        await asyncio.wait_for(stopping, 2)
    assert app._shutdown_event.is_set()
    assert not host.catalog_status["restart_required"]
    assert not any(
        t.status == "running" for t in host._task_manager.list_tasks(owner="sample")
    )


async def test_unresponsive_provider_prevents_restart_without_hanging_shutdown(
    host, tmp_path
):
    from nahida_bot.core.exceptions import PluginStateError

    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            async def on_load(self):
                self.release=asyncio.Event()
                self.finished=asyncio.Event()
                self.api.register_provider_type("m5-shutdown",lambda config:self)
            async def close(self):
                try: await self.release.wait()
                except asyncio.CancelledError: await self.release.wait()
                finally:self.finished.set()
    """,
        load_phase="pre-agent",
    )
    create_provider("m5-shutdown")
    try:
        with pytest.raises(PluginStateError, match="restart"):
            await asyncio.wait_for(host.disable("sample"), timeout=2)
        assert (
            host.catalog_status["active"] == 0
            and host.catalog_status["restart_required"] == 1
        )
        assert not plugin.finished.is_set()
    finally:
        plugin.release.set()
        await asyncio.wait_for(plugin.finished.wait(), 1)


@pytest.mark.parametrize("change", ["revision", "stop"])
@pytest.mark.parametrize("native_permits", [True, False])
async def test_in_progress_handler_cannot_start_another_effect_on_revoked_work(
    host, tmp_path, change, native_permits
):
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            async def on_load(self):
                self.entered=asyncio.Event()
                self.resume=asyncio.Event()
                self.api.register_tool("wait_and_write","run",{},self.run)
            async def run(self):
                self.entered.set()
                await self.resume.wait()
                await self.api.plugin_data_set("after_stop","should never be written")
                return "done"
    """,
    )
    pool = require_m5().PermitPool(1)
    executor = RegistryToolExecutor(
        host.tool_registry, permit_pool=pool if native_permits else None
    )
    work = WorkItem(SessionLane(), ALICE, (), asyncio.Event())
    call = ToolCall("request", "wait_and_write", {})
    with (
        acting(identity(ALICE)),
        dispatch_context(work, 0, ALICE, CHAT, None, [call]),
        executor.batch_scope(),
    ):
        pending = asyncio.create_task(executor.execute(call))
        await asyncio.wait_for(plugin.entered.wait(), 2)
        if change == "revision":
            assert work.amend("new subject")
        else:
            work.stop.set()
        plugin.resume.set()
        with pytest.raises(PermissionError):
            await pending
    assert await plugin.api.plugin_data_get("after_stop") is None
    assert pool.snapshot == (1, 0, 0)


async def test_desktop_refresh_does_not_inherit_user_credentials(host):
    from nahida_bot.core.task_runtime.deadlines import deadline_scope, remaining_seconds

    observed = []

    async def synced():
        observed.append((current_session.get(), remaining_seconds()))

    runtime = host.desktop_surface_registry
    runtime.set_change_callback(synced)
    with acting(identity(ALICE)), deadline_scope(5):
        runtime._notify_changed()
        await asyncio.sleep(0)
        assert current_session.get().actor_account_key == ALICE
    assert observed == [(None, None)]
