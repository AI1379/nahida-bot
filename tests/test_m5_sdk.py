"""Compatibility and ownership boundaries at the trusted BotAPI adapter."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nahida_bot_sdk.runtime import start_consumer

from nahida_bot.plugins.image_generation.client import ImageGenerationError
from nahida_bot.plugins.image_generation.config import CodexImagesBackendConfig
from nahida_bot.plugins.manager import PluginState
from nahida_bot.plugins.native_api import NativeBotAPI, capabilities
from tests import test_m5_catalog
from tests.test_m5_catalog import make_plugin
from tests.test_m5_edges import ALICE, acting, identity, load

host = test_m5_catalog.host


@pytest.mark.parametrize("allowed", [True, False])
async def test_read_history_requires_the_manifest_memory_grant(host, tmp_path, allowed):
    plugin = await load(
        host,
        tmp_path,
        "class Example(Plugin): pass",
        permissions={"memory": {"read": allowed}},
    )
    service = SimpleNamespace(read_chat_turns=AsyncMock(return_value=[]))
    plugin.api._host._memory_service = lambda: service
    with acting(identity(ALICE)):
        if allowed:
            assert await plugin.api.read_chat_history() == []
            service.read_chat_turns.assert_awaited_once()
            assert (
                service.read_chat_turns.await_args.kwargs["chat_address"]
                == "test:group:room"
            )
        else:
            with pytest.raises(PermissionError):
                await plugin.api.read_chat_history()
            service.read_chat_turns.assert_not_called()
        with pytest.raises(PermissionError):
            await plugin.api.search_chats("anything")


def test_collection_port_only_for_bundled_kb_with_llm_permissions():
    from nahida_bot.plugins.manifest import parse_manifest

    name = "get_document_store_manager"
    assert name not in NativeBotAPI.extensions("builtin-commands", True)
    manifest = parse_manifest(Path("nahida_bot/plugins/knowledge_base/plugin.yaml"))
    ports = NativeBotAPI.extensions(manifest.id, True)
    assert name in ports and name in capabilities(manifest, ports)
    assert name not in capabilities(
        manifest, NativeBotAPI.extensions(manifest.id, False)
    )
    manifest.permissions.llm_access = False
    assert name not in capabilities(manifest, ports)


@pytest.mark.parametrize(
    "missing,diagnostic",
    [
        ("manager", "Provider manager"),
        ("slot", "auth login codex"),
        ("resolver", "not a Codex provider"),
        ("invalid", "not a Codex provider"),
    ],
)
async def test_image_provider_configuration_errors_survive_the_native_adapter(
    host, missing, diagnostic
):
    manager = None
    if missing != "manager":
        slot = None if missing == "slot" else SimpleNamespace(provider=object())
        if missing == "invalid":
            slot = SimpleNamespace(
                provider=SimpleNamespace(_resolve_token=lambda: None)
            )
        manager = SimpleNamespace(get=lambda _: slot)
    host.set_runtime_services(provider_manager=manager)
    await host.discover([Path("nahida_bot/plugins/image_generation")])
    await host.enable("image_generation")
    plugin = host.get_record("image_generation").instance
    resolver = plugin._build_codex_token_resolver(
        CodexImagesBackendConfig(provider_id="codex")
    )
    with pytest.raises(ImageGenerationError, match=diagnostic) as error:
        await resolver()
    assert error.value.code == "image_generation_not_configured"
    await host.disable("image_generation")
    with pytest.raises(PermissionError):
        await resolver()


@pytest.mark.parametrize("consumer", [False, True])
async def test_background_failure_reports_owner_and_error_type_only(
    host, tmp_path, consumer
):
    plugin = await load(host, tmp_path, "class Example(Plugin): pass")
    logger = plugin.api._host._logger = Mock()

    async def fail():
        raise RuntimeError("private connection details")

    if consumer:
        await start_consumer(plugin.api, fail)
    else:
        plugin.api.create_background_task(fail(), name="private connection details")
    tasks = tuple(plugin.api._calls._running)
    await asyncio.gather(*tasks, return_exceptions=True)
    logger.warning.assert_called_once()
    event = logger.warning.call_args
    assert event.args[0] == "plugin.background_task_failed"
    assert event.kwargs["plugin_id"] == "sample"
    assert event.kwargs["generation"] == host.get_record("sample").generation
    assert event.kwargs["error_type"] == "RuntimeError"
    assert "private connection details" not in str(event)


async def test_cancelling_owned_background_work_is_not_a_failure(host, tmp_path):
    plugin = await load(host, tmp_path, "class Example(Plugin): pass")
    logger = plugin.api._host._logger = Mock()
    task = plugin.api.create_background_task(asyncio.Event().wait())
    await host.disable("sample")
    assert task.cancelled()
    logger.warning.assert_not_called()


async def test_partial_task_publication_hands_each_coroutine_to_one_owner(
    host, tmp_path, monkeypatch
):
    make_plugin(
        tmp_path,
        "handoff",
        """
    class Example(Plugin):
        async def on_load(self):
            for name in ("first","reject","remaining"):
                self.api.spawn_task(name,self.run())
        async def run(self):
            await asyncio.Event().wait()
    """,
    )
    await host.discover([tmp_path])
    await host.load("handoff")
    api = host.get_record("handoff").api_bridge
    received = {}

    def handoff(*, name, coro, **kwargs):
        received[name] = coro
        if name == "reject":
            coro.close()
            raise ValueError("rejected at spawn")

    monkeypatch.setattr(host._task_manager, "spawn", handoff)
    try:
        await host.enable("handoff")
        assert host.get_record("handoff").state == PluginState.ERROR
        assert list(received) == ["first", "reject"]
        assert not api._waiting and not host.catalog_status["active"]
        assert inspect.getcoroutinestate(received["first"]) == inspect.CORO_CREATED
        assert inspect.getcoroutinestate(received["reject"]) == inspect.CORO_CLOSED
    finally:
        for coro in received.values():
            coro.close()


async def test_duplicate_background_submission_closes_only_rejected_source_once(
    host, tmp_path
):
    plugin = await load(host, tmp_path, "class Example(Plugin): pass")
    plugin.api.spawn_task("same", asyncio.Event().wait())
    rejected = Mock()
    with pytest.raises(ValueError, match="already exists"):
        plugin.api.spawn_task("same", rejected)
    rejected.close.assert_called_once_with()


async def test_cancelling_during_task_admission_closes_unstarted_source_once(
    host, tmp_path
):
    plugin = await load(host, tmp_path, "class Example(Plugin): pass")
    pending = asyncio.Event()

    async def begin(**kwargs):
        pending.set()
        await asyncio.Event().wait()

    host._task_manager.coordination_store = SimpleNamespace(begin_effect=begin)
    source = Mock()
    plugin.api.spawn_task("waiting", source)
    await asyncio.wait_for(pending.wait(), 2)
    await host.disable("sample")
    source.close.assert_called_once_with()


async def test_explicit_provider_close_revokes_saved_methods_without_plugin_disable(
    host, tmp_path
):
    from nahida_bot.agent.providers.registry import create_provider

    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            async def on_load(self):
                self.calls=0
                self.api.register_provider_type("m5-explicit-close",lambda config:self)
            async def chat(self):
                self.calls+=1
                return "ok"
            def status(self):
                self.calls+=1
                return "live"
            async def close(self):
                pass
    """,
        load_phase="pre-agent",
    )
    provider = create_provider("m5-explicit-close")
    chat = provider.chat
    status = provider.status
    assert await chat() == "ok" and status() == "live"
    await provider.close()
    with pytest.raises(PermissionError):
        await chat()
    with pytest.raises(PermissionError):
        status()
    assert plugin.calls == 2


async def test_image_token_uses_the_live_host_provider_once_per_request(host):
    token = object()
    resolve = AsyncMock(return_value=token)
    manager = {
        "codex": SimpleNamespace(provider=SimpleNamespace(_resolve_token=resolve))
    }
    host.set_runtime_services(provider_manager=manager)
    await host.discover([Path("nahida_bot/plugins/image_generation")])
    await host.enable("image_generation")
    plugin = host.get_record("image_generation").instance
    resolver = plugin._build_codex_token_resolver(
        CodexImagesBackendConfig(provider_id="codex")
    )
    assert await resolver() is token
    manager.clear()
    with pytest.raises(ImageGenerationError, match="auth login codex"):
        await resolver()
    resolve.assert_awaited_once_with()
