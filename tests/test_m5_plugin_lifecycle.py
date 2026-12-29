"""Offline lifecycle and SDK regressions with real catalogs and SQLite."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from nahida_bot.plugins.mcp.config import MCPServerConfig
from tests import test_m5_catalog, test_m5_matrix
from tests.test_m5_catalog import PluginLoadError, PluginState, make_plugin
from tests.test_mcp_plugin import _make_mcp_tool

host = test_m5_catalog.host
matrix = test_m5_matrix.host


@pytest.mark.parametrize("alias_count", [127, 128])
async def test_reload_preserves_live_command_on_declaration_error(
    host, tmp_path, alias_count
):
    mod = make_plugin(
        tmp_path,
        "review",
        """
    class Example(Plugin):
        async def on_load(self):
            self.api.register_command("check", self.run, aliases=["a"+str(i) for i in range(1)])
        async def run(self, **kw):
            return "old"
    """,
        permissions={},
    )
    source = tmp_path / "review" / (mod + ".py")
    await host.discover([tmp_path])
    await host.enable("review")
    before = host.get_record("review").generation
    assert await host.command_registry.get("check").handler() == "old"
    source.write_text(
        source.read_text(encoding="utf8")
        .replace("range(1)", f"range({alias_count})")
        .replace('"old"', '"new"'),
        encoding="utf8",
    )
    try:
        await host.reload("review")
    except PluginLoadError:
        assert alias_count == 128
    rec = host.get_record("review")
    route = host.command_registry.get("check")
    current = await route.handler() if route is not None else None
    if alias_count == 127:
        assert current == "new" and rec.generation > before
    else:
        assert (
            rec.state is PluginState.ENABLED
            and current == "old"
            and rec.generation == before
        )


@pytest.mark.parametrize("change", ["entry", "helper", "missing", "broken"])
async def test_local_module_refresh(host, tmp_path, change):
    helper = "review_helper_" + uuid4().hex
    name = make_plugin(
        tmp_path,
        "review",
        f"""
    from {helper} import value
    class Example(Plugin):
        @register_command("version")
        async def run(self,**kw):
            return "v1/" + value
    """,
        permissions={},
    )
    entry = tmp_path / "review" / (name + ".py")
    module = tmp_path / "review" / (helper + ".py")
    module.write_text('value="first"', encoding="utf8")
    try:
        await host.discover([tmp_path])
        await host.enable("review")
        old = host.get_record("review").generation
        assert await host.command_registry.get("version").handler() == "v1/first"
        entry.write_text(
            entry.read_text(encoding="utf8").replace("v1/", "v2/"), encoding="utf8"
        )
        if change in ("missing", "broken"):
            if change == "missing":
                module.unlink()
            else:
                module.write_text("def invalid(", encoding="utf8")
            with pytest.raises(PluginLoadError):
                await host.reload("review")
            assert host.get_record("review").generation == old
            assert await host.command_registry.get("version").handler() == "v1/first"
            return
        if change == "helper":
            module.write_text('value="second"', encoding="utf8")
        await host.reload("review")
        now = host.get_record("review").generation
        actual = await host.command_registry.get("version").handler()
        assert now > old and actual == (
            "v2/second" if change == "helper" else "v2/first"
        )
    finally:
        sys.modules.pop(helper, None)


@pytest.mark.parametrize("overlap", [False, True])
async def test_mcp_replace_during_remove(matrix, monkeypatch, overlap):
    entered, release = asyncio.Event(), asyncio.Event()

    async def old_close():
        entered.set()
        await release.wait()

    def fake(key, cfg):
        label = cfg.url.rsplit("/", 1)[1]
        return SimpleNamespace(
            server_key=key,
            is_connected=True,
            connect=AsyncMock(),
            list_tools=AsyncMock(return_value=[_make_mcp_tool(label)]),
            disconnect=old_close if label == "first" else AsyncMock(),
        )

    monkeypatch.setattr("nahida_bot.plugins.mcp.plugin.MCPServerConnection", fake)
    url = "https://mock.invalid/"
    plugin = await test_m5_matrix._enable(
        matrix, "mcp", allowed_dynamic_url_prefixes=[url]
    )
    first = MCPServerConfig(transport="sse", url=url + "first")
    second = MCPServerConfig(transport="sse", url=url + "second")
    assert (await plugin.add_server("demo", first))["status"] == "connected"
    remove = asyncio.create_task(plugin.remove_server("demo"))
    await asyncio.wait_for(entered.wait(), 3)
    add = None
    try:
        if overlap:
            add = asyncio.create_task(plugin.add_server("demo", second))
            # A later update cannot commit while removal still owns the key.
            await asyncio.sleep(0)
            assert not add.done()
            saved = await plugin.api.plugin_data_get("server:demo")
            assert saved and saved["url"] == first.url
    finally:
        release.set()
    removed = await remove
    added = await add if add is not None else await plugin.add_server("demo", second)
    rec = await plugin.api.plugin_data_get("server:demo")
    live = matrix.manager.tool_registry.get("demo__second") is not None
    assert removed["status"] == "removed" and added["status"] == "connected"
    assert live and rec and rec["url"] == second.url
    await matrix.manager.disable("mcp")
    await matrix.manager.enable("mcp")
    assert matrix.manager.tool_registry.get("demo__second") is not None


@pytest.mark.parametrize("operation", ["steady", "reload", "cycle"])
async def test_configured_provider_after_lifecycle_change(tmp_path, operation):
    from nahida_bot.agent.providers.registry import create_provider
    from nahida_bot.core.app import Application
    from nahida_bot.core.config import AgentRuntimeConfig, ProviderEntryConfig, Settings
    from nahida_bot.gateway.routes.plugins import (
        disable_plugin,
        enable_plugin,
        reload_plugin,
    )
    from nahida_bot.plugins.manager import PluginManager

    test_m5_catalog.require_m5()
    provider_type = "local-" + uuid4().hex[:8]
    make_plugin(
        tmp_path,
        "review",
        f"""
    from nahida_bot.agent.tokenization import CharacterEstimateTokenizer
    from nahida_bot.agent.providers import ChatProvider, ProviderResponse
    class Provider(ChatProvider):
        name="offline"
        tokenizer=CharacterEstimateTokenizer()
        async def _chat_impl(self,**kw):
            return ProviderResponse("synthetic")
        async def close(self): pass

    class Example(Plugin):
        async def on_load(self):
            self.api.register_provider_type("{provider_type}", lambda cfg: Provider())
    """,
        load_phase="pre-agent",
        permissions={},
    )
    settings = Settings(
        db_path=str(tmp_path / "app.db"),
        workspace_base_dir=str(tmp_path / "work"),
        providers={
            "offline": ProviderEntryConfig(
                type=provider_type, api_key="dummy", models=["demo"]
            )
        },
        default_provider="offline",
        agent_runtime=AgentRuntimeConfig(plugin_backend="rust"),
    )
    app = Application(settings=settings)
    manager = app.plugin_manager = PluginManager(app.event_bus, plugin_backend="rust")
    try:
        await manager.discover([tmp_path])
        await manager.enable("review")
        await app._init_agent_subsystem()
        manager.set_runtime_services(
            provider_manager=app._provider_manager, model_router=app._model_router
        )

        def configured():
            return app._provider_manager.resolve_model("offline/demo").provider

        first = configured()
        assert (await first.chat(messages=[])).content == "synthetic"
        if operation == "reload":
            action = await reload_plugin("review", app=app)
            assert action.state == "enabled"
        elif operation == "cycle":
            await disable_plugin("review", app=app)
            action = await enable_plugin("review", app=app)
            assert action.state == "enabled"
        fresh = create_provider(provider_type)
        assert (await fresh.chat(messages=[])).content == "synthetic"
        await fresh.close()
        try:
            answer = (await configured().chat(messages=[])).content
        except PermissionError:
            answer = "retired"
        assert answer == "synthetic"
        assert app.agent_loop.provider is configured()
        if operation != "steady":
            assert configured() is not first
            with pytest.raises(PermissionError):
                await first.chat(messages=[])
    finally:
        await manager.shutdown_all()
        await app.stop()


@pytest.mark.parametrize("entry", ["managed", "sdk"])
async def test_background_work_uses_shared_capacity(matrix, tmp_path, entry):
    from nahida_bot_sdk.runtime import background_task

    from nahida_bot.db.repositories.coordination import CoordinationStore
    from tests.test_m5_edges import load

    vm = matrix.manager
    tasks = matrix.tasks
    tasks.coordination_store = matrix.channels.coordination_store = CoordinationStore(
        matrix.db
    )
    tasks.permits = test_m5_catalog.require_m5().PermitPool(1)
    plugin = await load(vm, tmp_path, "class Example(Plugin): pass", permissions={})
    started = asyncio.Event()
    release = asyncio.Event()
    extra = asyncio.Event()

    async def occupy():
        started.set()
        await release.wait()

    async def second():
        extra.set()

    plugin.api.spawn_task("hold", occupy())
    await asyncio.wait_for(started.wait(), 3)
    try:
        assert tasks.permits.snapshot == (0, 1, 0)
        if entry == "managed":
            plugin.api.spawn_task("more", second())
            task = tasks._tasks["sample:more"].task
        else:
            task = background_task(plugin.api, second(), name="more")
        done, _ = await asyncio.wait({task}, timeout=0.2)
        if not done:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        records = [
            row[0]
            for row in await matrix.db.fetch_all(
                "SELECT state FROM coordination_effects WHERE kind='plugin_task' ORDER BY rowid"
            )
        ]
        assert not extra.is_set()
        assert records == ["confirmed", "unstarted"]
    finally:
        release.set()
        await vm.disable("sample")


async def test_background_helper_detaches_request(matrix, tmp_path):
    from tests.test_m5_edges import ALICE, acting, identity, load

    vm = matrix.manager
    await load(
        vm,
        tmp_path,
        """
    from nahida_bot_sdk.runtime import background_task
    class Example(Plugin):
        async def on_load(self):
            self.api.register_tool("probe_background", "probe", {}, self.run)
        async def run(self):
            async def detached():
                return "inherited" if self.api.actor_account_key else "detached"
            return await background_task(self.api,detached(),name="probe")
    """,
        permissions={},
    )
    with acting(identity(ALICE)):
        observed = await vm.tool_registry.get("probe_background").handler()
    assert observed == "detached"


async def test_sdk_task_drains_when_owner_disabled(matrix, tmp_path):
    from tests.test_m5_edges import load

    vm = matrix.manager
    instance = await load(
        vm,
        tmp_path,
        """
    from nahida_bot_sdk.runtime import background_task
    class Example(Plugin):
        async def on_enable(self):
            self.started=asyncio.Event()
            self.ended=asyncio.Event()
            self.task=background_task(self.api,self.work(),name="offline")
        async def work(self):
            self.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.ended.set()
    """,
        permissions={},
    )
    try:
        await asyncio.wait_for(instance.started.wait(), 3)
        await vm.disable("sample")
        await asyncio.sleep(0)
        assert instance.ended.is_set() and instance.task.done()
    finally:
        instance.task.cancel()
        await asyncio.gather(instance.task, return_exceptions=True)
