"""Rollback ownership, bounded teardown and external indexes in the M5 catalog."""

from __future__ import annotations

import asyncio
import gc
import sys
import weakref
from types import SimpleNamespace

import pytest

from nahida_bot.agent.providers.registry import (
    create_provider,
    register_runtime_provider,
    unregister_runtime_provider,
)
from nahida_bot.core.exceptions import PluginLoadError, PluginStateError
from nahida_bot.plugins.manager import PluginState
from nahida_bot.plugins.plugin_calls import PluginCalls
from tests import test_m5_catalog
from tests.test_m5_edges import load

host = test_m5_catalog.host

RELOAD_SOURCE = """
    class Example(Plugin):
        async def on_load(self):
            self.cleanup=[]
            self.mode = self.manifest.config.get("mode")
            self.api.register_tool("echo", "probe", {}, self.echo)
            if self.mode == "publish":
                self.api.defer_until_active(self.fail)
        def fail(self):
            raise RuntimeError("synthetic failure")
        async def echo(self):
            return "live"
        async def on_enable(self):
            if self.mode in ("prepare", "unclean"):
                self.fail()
        async def on_disable(self):
            self.cleanup.append("disable")
            if self.mode == "unclean":
                self.fail()
        async def on_unload(self):
            self.cleanup.append("unload")
"""


@pytest.mark.parametrize("shutdown", [False, True])
async def test_quarantined_candidate_cannot_prevent_stopping_live_generation(
    host, tmp_path, shutdown
):
    old = await load(host, tmp_path, RELOAD_SOURCE, permissions={})
    host.apply_config("sample", {"mode": "unclean"})
    with pytest.raises(PluginLoadError):
        await host.reload("sample")
    record = host.get_record("sample")
    assert record.restart_required and record.state == PluginState.ENABLED
    assert await host.tool_registry.get("echo").handler() == "live"
    if shutdown:
        await host.shutdown_all()
    else:
        await host.disable("sample")
        await host.disable("sample")
    assert old.cleanup == ["disable", "unload"]
    assert host.catalog_status["active"] == host.catalog_status["entries"] == 0
    assert record.instance is None and record.restart_required
    with pytest.raises(PluginStateError, match="restart"):
        await host.enable("sample")


async def test_commit_failure_after_retiring_old_generation_is_visible_and_recoverable(
    host, tmp_path
):
    old = await load(host, tmp_path, RELOAD_SOURCE, permissions={})
    host.apply_config("sample", {"mode": "publish"})
    with pytest.raises(PluginLoadError):
        await host.reload("sample")
    record = host.get_record("sample")
    assert old.cleanup == ["disable", "unload"]
    assert record.state == PluginState.ERROR and "replacement" in record.error_message
    assert not record.restart_required and record.instance is None
    assert host.catalog_status["active"] == host.catalog_status["preparing"] == 0
    host.apply_config("sample", {"mode": "ok"})
    await host.enable("sample")
    assert record.state == PluginState.ENABLED and not record.error_message
    assert await host.tool_registry.get("echo").handler() == "live"


async def test_shutdown_can_unload_a_fenced_preparing_generation(
    host, tmp_path, monkeypatch
):
    test_m5_catalog.make_plugin(
        tmp_path,
        "sample",
        """
        class Example(Plugin):
            unloaded = 0
            async def on_unload(self):
                self.unloaded += 1
        """,
        permissions={},
    )
    await host.discover([tmp_path])
    entered, release = asyncio.Event(), asyncio.Event()

    async def pending_event(name, record):
        if name == "PluginLoaded":
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()

    monkeypatch.setattr(host, "_publish_plugin_event", pending_event)
    loading = asyncio.create_task(host.load("sample"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        record = host.get_record("sample")
        plugin = record.instance
        await asyncio.wait_for(host.shutdown_all(), 2)
        assert plugin.unloaded == 1
        assert record.restart_required and record.instance is None
        assert record.state == PluginState.UNLOADED
        assert not host.catalog_status["preparing"]
    finally:
        release.set()
        await asyncio.gather(loading, return_exceptions=True)


async def test_shutdown_takes_over_both_hooks_for_a_stalled_activation(host, tmp_path):
    test_m5_catalog.make_plugin(
        tmp_path,
        "sample",
        """
        class Example(Plugin):
            cleanup = []
            entered = asyncio.Event()
            release = asyncio.Event()
            finished = asyncio.Event()
            async def on_enable(self):
                self.entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await self.release.wait()
                finally:
                    self.finished.set()
            async def on_disable(self):
                self.cleanup.append("disable")
            async def on_unload(self):
                self.cleanup.append("unload")
        """,
    )
    await host.discover([tmp_path])
    await host.load("sample")
    record = host.get_record("sample")
    plugin = record.instance
    starting = asyncio.create_task(host.enable("sample"))
    try:
        await asyncio.wait_for(plugin.entered.wait(), 2)
        await asyncio.wait_for(host.shutdown_all(), 2)
        await asyncio.gather(starting, return_exceptions=True)
        await host.shutdown_all()
        assert plugin.cleanup == ["disable", "unload"]
        assert record.restart_required and not host.catalog_status["active"]
    finally:
        plugin.release.set()
        await asyncio.wait_for(plugin.finished.wait(), 2)


async def test_failed_start_keeps_drain_reason_and_runs_hooks_only_once(host, tmp_path):
    test_m5_catalog.make_plugin(
        tmp_path, "sample", RELOAD_SOURCE, permissions={}, config={"mode": "unclean"}
    )
    await host.discover([tmp_path])
    await host.load("sample")
    record = host.get_record("sample")
    plugin = record.instance
    await host.enable("sample")
    assert record.state == PluginState.ERROR and record.restart_required
    assert "restart" in record.error_message and "on_enable" in record.error_message
    await host.shutdown_all()
    await host.shutdown_all()
    assert record.state == PluginState.ERROR
    assert plugin.cleanup == ["disable", "unload"]


@pytest.mark.parametrize("shutdown", [False, True])
async def test_rollback_survives_cancellation_until_private_module_is_discarded(
    host, tmp_path, monkeypatch, shutdown
):
    old = await load(host, tmp_path, RELOAD_SOURCE, permissions={})
    host.apply_config("sample", {"mode": "prepare"})
    entered, release = asyncio.Event(), asyncio.Event()
    drain = PluginCalls.drain
    before = set(sys.modules)
    staged = []

    async def paused(calls, timeout):
        if calls is not old.api._calls:
            staged.extend(
                name
                for name in set(sys.modules) - before
                if "_nahida_generation_" in name
            )
            entered.set()
            await release.wait()
        return await drain(calls, timeout)

    monkeypatch.setattr(PluginCalls, "drain", paused)
    task = asyncio.create_task(host.reload("sample"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if shutdown:
            await asyncio.wait_for(host.shutdown_all(), 2)
            assert old.cleanup == ["disable", "unload"]
        else:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert staged and all(name not in sys.modules for name in staged)
    assert task.cancelled()
    assert not host.catalog_status["preparing"]
    if not shutdown:
        assert await host.tool_registry.get("echo").handler() == "live"
        assert not host.get_record("sample").restart_required
    else:
        assert not host.catalog_status["active"]
        assert host.get_record("sample").restart_required


PROVIDER_SOURCE = """
    class Provider:
        def __init__(self,plugin,config):
            self.plugin=plugin
            self.label=config["label"]
        async def close(self):
            self.plugin.closed.append(self.label)
            if self.label=="fail":
                raise RuntimeError("synthetic provider failure")
            if self.label=="block":
                self.plugin.entered.set()
                await self.plugin.release.wait()
    class Example(Plugin):
        async def on_load(self):
            self.closed=[]
            self.entered=asyncio.Event()
            self.release=asyncio.Event()
            self.api.register_provider_type("m5-retirement",lambda config:Provider(self,config))
"""


async def _providers(host, tmp_path):
    return await load(host, tmp_path, PROVIDER_SOURCE, load_phase="pre-agent")


async def test_explicit_close_releases_provider_reference(host, tmp_path):
    plugin = await _providers(host, tmp_path)
    provider = create_provider("m5-retirement", label="closed")
    ref = weakref.ref(provider)
    await provider.close()
    await provider.close()
    del provider
    await asyncio.sleep(0)
    gc.collect()
    assert ref() is None
    await host.disable("sample")
    assert plugin.closed == ["closed"]


async def test_explicit_close_failure_is_remembered_without_retaining_provider(
    host, tmp_path
):
    plugin = await _providers(host, tmp_path)
    provider = create_provider("m5-retirement", label="fail")
    with pytest.raises(RuntimeError, match="synthetic provider failure"):
        await provider.close()
    assert not plugin.api._routes._providers
    with pytest.raises(PluginStateError, match="restart"):
        await host.disable("sample")
    # Application.stop closes its own cached provider handles a second time.
    await provider.close()
    assert plugin.closed == ["fail"]


async def test_teardown_closes_every_live_provider_even_when_one_fails(host, tmp_path):
    plugin = await _providers(host, tmp_path)
    create_provider("m5-retirement", label="fail")
    create_provider("m5-retirement", label="second")
    with pytest.raises(PluginStateError, match="restart"):
        await host.disable("sample")
    await host.shutdown_all()
    assert sorted(plugin.closed) == ["fail", "second"]
    assert not plugin.api._routes._providers


async def test_retirement_observes_an_explicit_close_already_in_progress(
    host, tmp_path
):
    plugin = await _providers(host, tmp_path)
    provider = create_provider("m5-retirement", label="block")
    task = asyncio.create_task(provider.close())
    try:
        await asyncio.wait_for(plugin.entered.wait(), 2)
        with pytest.raises(PluginStateError, match="restart"):
            await asyncio.wait_for(host.disable("sample"), 2)
        # A second Application.stop close must not wait beyond the catalog's
        # deadline for a provider already marked as requiring a restart.
        await asyncio.wait_for(provider.close(), 0.2)
    finally:
        plugin.release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert plugin.closed == ["block"]


async def test_retirement_cannot_unregister_new_factory_of_same_owner(host, tmp_path):
    await _providers(host, tmp_path)
    assert unregister_runtime_provider("m5-retirement", owner_plugin_id="sample")
    marker = SimpleNamespace()
    register_runtime_provider(
        "m5-retirement", lambda config: marker, owner_plugin_id="sample"
    )
    try:
        await host.disable("sample")
        assert create_provider("m5-retirement") is marker
    finally:
        unregister_runtime_provider("m5-retirement", owner_plugin_id="sample")


async def test_page_replacement_rollback_and_retirement_preserve_current_binding(
    host, tmp_path
):
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            async def on_load(self):
                self.api.register_page_handler("demo",self.page)
            async def page(self,action,payload):
                return {"source":"old"}
    """,
    )
    routes = plugin.api._routes

    async def replace(action, payload):
        return {"source": "new"}

    def update():
        routes.declared._page_handlers["demo"] = replace

    with pytest.raises(RuntimeError):
        routes.change(update, expected=host.catalog_status["version"] + 1)
    assert await plugin.api.dispatch_page_action("demo", "check", {}) == {
        "source": "old"
    }
    routes.change(update)
    assert await plugin.api.dispatch_page_action("demo", "check", {}) == {
        "source": "new"
    }
    foreign = object()
    routes.api._page_handlers["demo"] = foreign
    await host.disable("sample")
    assert routes.api._page_handlers["demo"] is foreign
