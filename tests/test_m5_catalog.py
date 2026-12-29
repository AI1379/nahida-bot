"""P1: run the same plugin package through both SDK backends, offline."""

from __future__ import annotations

import asyncio
import os
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import yaml
from nahida_bot_sdk import OutboundMessage
from nahida_bot_sdk.services import PluginServiceContext

from nahida_bot.core.channel_registry import ChannelRegistry
from nahida_bot.core.context import SessionContext, current_session
from nahida_bot.core.exceptions import PluginLoadError, PluginStateError
from nahida_bot.core.tasks import TaskManager
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.sqlite_plugin_data_repo import (
    SQLitePluginDataRepository,
)
from nahida_bot.gateway.services.webhost import WebHostService
from nahida_bot.plugins.catalog import require_plugin_native
from nahida_bot.plugins.manager import PluginManager, PluginState
from tests.test_plugin_manager import _create_facets_only_plugin, _make_event_bus


def require_m5():
    try:
        return require_plugin_native()
    except RuntimeError:
        if os.environ.get("NAHIDA_REQUIRE_M5") == "1":
            raise
        pytest.skip("Build the M5 wheel or require it with NAHIDA_REQUIRE_M5=1")


def make_plugin(parent: Path, name: str, code: str, **overrides):
    folder = parent / name
    folder.mkdir()
    module = "m5_" + uuid4().hex
    spec = dict(
        id=name,
        name=name,
        version="1.0",
        entrypoint=module + ":Example",
        permissions=dict(
            network=dict(inbound=True, outbound=["*"]),
            plugin_data=dict(read=True, write=True),
        ),
        contributes=dict(
            pages=[dict(id="demo", entry="page.html", target="webui.admin")]
        ),
    )
    spec.update(overrides)
    (folder / "plugin.yaml").write_text(yaml.safe_dump(spec), encoding="utf8")
    (folder / (module + ".py")).write_text(
        "import asyncio\nfrom nahida_bot_sdk import Plugin,register_command,WebhookResponse\n"
        + textwrap.dedent(code),
        encoding="utf8",
    )
    return module


@pytest.fixture
async def host(tmp_path):
    require_m5()
    db = DatabaseEngine(tmp_path / "data.db")
    await db.initialize()
    bus = _make_event_bus()
    tm = TaskManager()
    channels = ChannelRegistry()
    manager = PluginManager(
        bus,
        plugin_backend="rust",
        channel_registry=channels,
        webhost_service=WebHostService(),
        task_manager=tm,
        plugin_data_repo=SQLitePluginDataRepository(db),
        plugin_drain_seconds=0.15,
    )
    try:
        yield manager
    finally:
        await manager.shutdown_all()
        await tm.shutdown(timeout=1)
        await bus.shutdown(timeout=1)
        await db.close()


@pytest.mark.parametrize("backend", ["python", "rust"])
async def test_unmodified_echo_roundtrip(backend):
    if backend == "rust":
        require_m5()
    manager = PluginManager(_make_event_bus(), plugin_backend=backend)
    await manager.discover([Path("plugins/echo")])
    try:
        for _ in range(3):
            await manager.enable("echo-plugin")
            cmd = manager.command_registry.get("echo")
            assert (
                cmd
                and (
                    await cmd.handler(args=" hello ", inbound=None, session_id="one")
                ).message.text
                == "hello"
            )
            assert len(manager.command_registry.all_commands()) == 2
            await manager.disable("echo-plugin")
            assert not manager.command_registry.all_commands()
            if backend == "rust":
                with pytest.raises(PermissionError):
                    await cmd.handler(args="late", inbound=None, session_id="one")
                assert (
                    manager.catalog_status["active"]
                    == manager.catalog_status["entries"]
                    == 0
                )
    finally:
        await manager.shutdown_all()


EXAMPLE = """
class Example(Plugin):
    @register_command("greet",aliases=["g"])
    async def hello(self, **kwargs):
        return self.api.actor_account_key

    async def tool(self,**kwargs):
        return "tool"

    async def service(self,operation,arguments,context):
        return {"actor":self.api.actor_account_key}

    async def callback(self, event):
        self.seen=True

    async def page(self,action,data):
        return {"ok":True}

    async def webhook(self, req):
        return WebhookResponse(body="ok")

    async def work(self):
        self.actor=self.api.actor_account_key
        self.started.set()
        await asyncio.Event().wait()

    async def on_load(self):
        from nahida_bot.core.events import PluginEnabled
        self.entered=asyncio.Event()
        self.release=asyncio.Event()
        self.started=asyncio.Event()
        self.seen=False
        self.api.register_tool("work","run",{"type":"object"},self.tool)
        self.api.register_plugin_service("ops.v1",self.service,desktop=True)
        self.api.register_webhook_endpoint("/demo",self.webhook)
        self.api.register_page_handler("demo",self.page)
        self.sub=self.api.subscribe(PluginEnabled,self.callback)
        self.api.spawn_task("bg",self.work())

    async def on_enable(self):
        self.entered.set()
        if self.manifest.config.get("wait"): await self.release.wait()
        if self.manifest.config.get("crash"): raise ValueError("startup refused")
"""


async def test_all_entrypoints_publish_together_and_revoke_on_disable(host, tmp_path):
    make_plugin(tmp_path, "example", EXAMPLE, config={"wait": True})
    await host.discover([tmp_path])
    await host.load("example")
    record = host.get_record("example")
    plugin = record.instance
    enable = asyncio.create_task(host.enable("example"))
    while not hasattr(plugin, "entered"):
        assert not enable.done()
        await asyncio.sleep(0)
    await asyncio.wait_for(plugin.entered.wait(), 1)
    assert not host.command_registry.get("g") and not host.tool_registry.all()
    assert not plugin.started.is_set() and not host.catalog_status["entries"]
    assert host.catalog_status["preparing"] == 1
    with pytest.raises(PluginStateError):
        await host.enable("example")
    plugin.release.set()
    await enable
    assert record.state == PluginState.ENABLED, record.error_message
    await asyncio.wait_for(plugin.started.wait(), 1)
    assert plugin.seen and plugin.actor == ""
    assert host.catalog_status["entries"] == 7
    assert host.command_registry.get("g") is host.command_registry.get("greet")
    assert host.catalog.core.lookup("command", "g")[1] == record.generation
    tool = host.tool_registry.get("work")
    assert await tool.handler() == "tool"
    assert await record.api_bridge.dispatch_page_action("demo", "a", {}) == {"ok": True}
    assert (
        await host.service_registry.call(
            "example:ops.v1", "x", {}, PluginServiceContext("user"), desktop=True
        )
    ) == {"actor": "user"}
    hook = dict(
        path="/demo",
        method="POST",
        body=b"",
        headers={},
        query={},
        client_host="loopback",
    )
    assert (await host._webhost_service.dispatch(**hook)).body == "ok"
    first = record.generation
    host.apply_config("example", {"wait": False})
    await host.reload("example")
    assert record.generation > first and record.state == PluginState.ENABLED
    plugin.sub.unsubscribe()
    with pytest.raises(PermissionError):
        await tool.handler()
    with pytest.raises(PermissionError):
        await plugin.api.plugin_data_set("wrong", "stale")
    assert await record.instance.api.plugin_data_get("wrong") is None
    assert host.catalog_status["entries"] == 7
    await host.disable("example")
    await host.disable("example")
    assert (await host._webhost_service.dispatch(**hook)).status_code == 404
    assert not host.command_registry.all_commands()
    assert all(
        host.catalog_status[k] == 0
        for k in ("active", "preparing", "entries", "calls", "objects")
    )


async def test_failure_rolls_back_staging_and_conflicting_activation(host, tmp_path):
    for name in ("first", "bad", "second"):
        make_plugin(tmp_path, name, EXAMPLE, config={"crash": name == "bad"})
    await host.discover([tmp_path])
    await host.enable("bad")
    assert host.get_record("bad").state == PluginState.ERROR
    assert host.catalog_status["entries"] == 0 and not host._task_manager.list_tasks()
    await host.enable("first")
    original = host.tool_registry.get("work")
    await host.enable("second")
    assert host.get_record("second").state == PluginState.ERROR
    assert (
        host.tool_registry.get("work") is original
        and await original.handler() == "tool"
    )
    assert len(host.command_registry.all_commands()) == 1
    assert host.catalog_status["preparing"] == 0 and host.catalog_status["active"] == 1
    assert host.catalog_status["entries"] == 7


async def test_cancelled_activation_discards_all_declarations(host, tmp_path):
    make_plugin(tmp_path, "cancel", EXAMPLE, config={"wait": True})
    await host.discover([tmp_path])
    await host.load("cancel")
    plugin = host.get_record("cancel").instance
    activation = asyncio.create_task(host.enable("cancel"))
    async with asyncio.timeout(2):
        while not hasattr(plugin, "entered"):
            assert not activation.done()
            await asyncio.sleep(0)
        await plugin.entered.wait()
    activation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await activation
    assert not plugin.started.is_set()
    assert not host.catalog_status["entries"] and not host.catalog_status["preparing"]


async def test_version_conflict_does_not_publish_or_rebind_old_tools(host, tmp_path):
    make_plugin(tmp_path, "pkg", EXAMPLE)
    await host.discover([tmp_path])
    await host.enable("pkg")
    api = host.get_record("pkg").instance.api
    old = host.tool_registry.get("work")
    v = api.catalog_version
    next_handler = AsyncMock(return_value="new")
    assert (
        await api.update_tools(v, ["work"], [("work", "second", {}, next_handler)]) > v
    )
    with pytest.raises(PermissionError):
        await old.handler()
    with pytest.raises(RuntimeError, match="version"):
        await api.update_tools(v, ["work"], [])
    assert await host.tool_registry.get("work").handler() == "new"
    assert len(host.tool_registry.all()) == 1


async def test_no_import_before_host_approval(host, tmp_path):
    module = make_plugin(
        tmp_path, "external", "raise AssertionError('must not import')"
    )
    host.trusted_plugin_ids = frozenset()
    await host.discover([tmp_path])
    with pytest.raises(PluginLoadError, match="approved"):
        await host.enable("external")
    assert module not in sys.modules and host.catalog_status["preparing"] == 0


async def test_no_implicit_fallback_for_missing_binding(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "nahida_exec_native", SimpleNamespace(API_VERSION=1)
    )
    with pytest.raises(RuntimeError, match="Incompatible M5"):
        PluginManager(_make_event_bus(), plugin_backend="rust")


async def test_facets_only_package_never_imports_gateway(host, tmp_path):
    _create_facets_only_plugin(tmp_path, "facet")
    await host.discover([tmp_path])
    await host.enable("facet")
    assert host.catalog.core.lookup("facet", "facet")
    assert host.get_record("facet").instance is None
    await host.disable("facet")
    assert not host.catalog_status["entries"]


async def test_actor_snapshot_and_background_work_are_not_shared(host, tmp_path):
    import inspect

    from nahida_bot_sdk.api import BotAPI

    from nahida_bot.core.task_runtime.deadlines import deadline_scope, remaining_seconds
    from nahida_bot.plugins.native_api import SDK_MEMBERS
    from nahida_bot.plugins.plugin_calls import current_plugin_call

    make_plugin(
        tmp_path,
        "actors",
        """
    class Example(Plugin):
        async def on_load(self):
            self.api.register_tool("probe","async",{},self.probe)
            self.entered=asyncio.Queue()
            self.release=asyncio.Event()
            self.saved={}
        async def probe(self, label, fail=False):
            from nahida_bot.core.task_runtime.deadlines import remaining_seconds
            async def delayed():
                await self.finish.wait()
                await self.api.plugin_data_set("leaked", label)
            async def background():
                return self.api.actor_account_key, remaining_seconds()
            initial=self.api.actor_account_key
            await self.entered.put(label)
            await self.release.wait()
            if fail: raise ValueError("test-only")
            self.saved[label]=asyncio.create_task(delayed())
            bg=await self.api.create_background_task(background())
            import json
            return json.dumps([initial,self.api.actor_account_key,bg])
    """,
    )
    await host.discover([tmp_path])
    await host.enable("actors")
    plugin = host.get_record("actors").instance
    api = plugin.api
    plugin.finish = asyncio.Event()
    assert isinstance(api, BotAPI)
    assert set(SDK_MEMBERS) == {k for k in vars(BotAPI) if not k.startswith("_")}
    for name in SDK_MEMBERS:
        spec = inspect.getattr_static(BotAPI, name)
        actual = inspect.getattr_static(type(api), name)
        assert isinstance(spec, property) == isinstance(actual, property), name
        if not isinstance(spec, property):
            assert inspect.iscoroutinefunction(actual) == inspect.iscoroutinefunction(
                spec
            ), name
            assert list(inspect.signature(actual).parameters) == list(
                inspect.signature(spec).parameters
            ), name

    async def run(label, fail=False):
        token = current_session.set(
            SessionContext("chat", "room", "session", authenticated_account_key=label)
        )
        try:
            with deadline_scope(8):
                return await host.tool_registry.get("probe").handler(
                    label=label, fail=fail
                )
        finally:
            assert current_plugin_call.get() is None and remaining_seconds() is None
            assert current_session.get().actor_account_key == label
            current_session.reset(token)

    work = [asyncio.create_task(run(actor, actor == "x")) for actor in ("a", "b", "x")]
    for _ in work:
        await asyncio.wait_for(plugin.entered.get(), 2)
    assert host.catalog_status["calls"] == 3
    plugin.release.set()
    a, b, failed = await asyncio.gather(*work, return_exceptions=True)
    import json

    from nahida_bot.plugins.plugin_calls import PluginCallbackError

    assert json.loads(a) == ["a", "a", ["", None]] and json.loads(b) == [
        "b",
        "b",
        ["", None],
    ]
    assert (
        isinstance(failed, PluginCallbackError)
        and failed.code == "plugin_handler_failed"
    )
    assert "test-only" not in str(failed)
    plugin.finish.set()
    for saved in plugin.saved.values():
        with pytest.raises(PermissionError):
            await saved
    assert not host.catalog_status["calls"]
    assert await api.plugin_data_get("leaked") is None


async def test_stubborn_callback_is_fenced_until_actual_exit(host, tmp_path):
    from nahida_bot.core.task_runtime.permits import Boundary

    make_plugin(
        tmp_path,
        "late",
        """
    class Example(Plugin):
        async def on_load(self):
            self.started=asyncio.Event()
            self.cleanup=asyncio.Event()
            self.done=asyncio.Event()
            self.api.register_tool("late","long",{},self.tool)
        async def tool(self):
            self.started.set()
            try: await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cleanup.set()
                await self.done.wait()
                try: await self.api.plugin_data_set("invalid",1)
                except PermissionError: self.denied=True
                return "late"
    """,
    )
    await host.discover([tmp_path])
    await host.enable("late")
    record = host.get_record("late")
    plugin = record.instance
    pool = require_m5().PermitPool(1)
    binding = Boundary("invoke", "", "here", "test", "late", 1)

    async def run():
        with binding.consume(pool, binding):
            await host.tool_registry.get("late").handler()

    future = asyncio.create_task(run())
    await asyncio.wait_for(plugin.started.wait(), 1)
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await future
    await asyncio.wait_for(plugin.cleanup.wait(), 1)
    assert host.catalog_status["calls"] == 1 and pool.snapshot == (0, 1, 0)
    plugin.done.set()
    async with asyncio.timeout(2):
        while host.catalog_status["calls"] or pool.snapshot[1]:
            await asyncio.sleep(0.001)
    assert plugin.denied and await plugin.api.plugin_data_get("invalid") is None
    assert pool.snapshot == (1, 0, 0)


async def test_no_replacement_while_callback_ignores_shutdown(host, tmp_path):
    make_plugin(
        tmp_path,
        "stuck",
        """
    class Example(Plugin):
        async def on_load(self):
            self.started=asyncio.Event()
            self.release=asyncio.Event()
            self.api.register_tool("hold","long",{},self.hold)
        async def hold(self):
            self.started.set()
            try:await asyncio.Event().wait()
            except asyncio.CancelledError:await self.release.wait()
            return "not deliverable"
    """,
    )
    await host.discover([tmp_path])
    await host.enable("stuck")
    record = host.get_record("stuck")
    plugin = record.instance
    task = asyncio.create_task(host.tool_registry.get("hold").handler())
    try:
        await asyncio.wait_for(plugin.started.wait(), 1)
        with pytest.raises(PluginStateError, match="restart"):
            await asyncio.wait_for(host.reload("stuck"), 2)
        assert record.restart_required and not host.tool_registry.get("hold")
        with pytest.raises(PluginStateError, match="restart"):
            await host.enable("stuck")
        assert host.catalog_status["calls"] == 1
    finally:
        plugin.release.set()
        with pytest.raises(PermissionError):
            await task
    assert host.catalog_status["calls"] == 0


async def test_activation_barrier_rejects_early_send_and_background_consumers(
    host, tmp_path
):
    make_plugin(
        tmp_path,
        "gate",
        """
    from nahida_bot_sdk.runtime import background_task
    class Example(Plugin):
        async def on_load(self):
            self.entered=asyncio.Event()
            self.ready=asyncio.Event()
            self.started=False
            self.task=background_task(self.api,self.consume())
        async def consume(self):
            self.started=True
        async def on_enable(self):
            self.entered.set()
            await self.ready.wait()
    """,
    )
    await host.discover([tmp_path])
    await host.load("gate")
    p = host.get_record("gate").instance
    t = asyncio.create_task(host.enable("gate"))
    async with asyncio.timeout(2):
        while not hasattr(p, "entered"):
            await asyncio.sleep(0)
        await p.entered.wait()
    assert not p.started
    with pytest.raises(PermissionError, match="published"):
        await p.api.send_message("room", OutboundMessage(text="never"), channel="fake")
    p.ready.set()
    await t
    await p.task
    assert p.started


async def test_graph_rejects_recursion_and_unauthorized_actor(host, tmp_path):
    make_plugin(
        tmp_path,
        "services",
        """
    class Example(Plugin):
        async def on_load(self):
            self.api.register_plugin_service("x",self.handler,desktop=True)
        async def handler(self,operation,args,ctx):
            return await self.api.call_plugin_service("services:x","y",{},actor_account_key=args.get("actor",""))
    """,
    )
    await host.discover([tmp_path])
    await host.enable("services")
    context = PluginServiceContext("alice")
    with pytest.raises(RuntimeError, match="cycle"):
        await host.service_registry.call("services:x", "a", {}, context, desktop=True)
    with pytest.raises(PermissionError, match="actor"):
        await host.service_registry.call(
            "services:x", "a", {"actor": "mallory"}, context, desktop=True
        )
    assert host.catalog_status["calls"] == 0


async def test_manifest_isolation_requirement_fails_before_import(host, tmp_path):
    module = make_plugin(tmp_path, "separate", "raise AssertionError('must not run')")
    path = tmp_path / "separate" / "plugin.yaml"
    manifest = yaml.safe_load(path.read_text())
    manifest["runtimes"] = {
        "gateway": {"entrypoint": manifest["entrypoint"], "isolation": "process"}
    }
    path.write_text(yaml.safe_dump(manifest))
    await host.discover([tmp_path])
    with pytest.raises(PluginLoadError, match="isolated host"):
        await host.enable("separate")
    assert module not in sys.modules and host.catalog_status["entries"] == 0


async def test_hot_reload_prepares_new_module_without_mutating_live_globals(
    host, tmp_path
):
    import gc
    import weakref

    code = """
    VALUE="old"
    class Example(Plugin):
        @register_command("version",aliases=["v"])
        async def version(self, **kwargs):
            return VALUE

        async def on_enable(self):
            if VALUE=="bad":
                raise RuntimeError("broken candidate")
    """
    module = make_plugin(tmp_path, "quiet", code, permissions={})
    path = tmp_path / "quiet" / (module + ".py")
    original = path.read_text()
    await host.discover([tmp_path])
    await host.enable("quiet")
    record = host.get_record("quiet")
    gen = record.generation
    saved = host.command_registry.get("v").handler
    old = weakref.ref(record.instance)
    path.write_text(original.replace('"old"', '"bad"'))
    with pytest.raises(PluginLoadError):
        await host.reload("quiet")
    assert host.get_record("quiet").state == PluginState.ENABLED
    assert record.generation == gen and await saved() == "old"
    assert host.catalog_status["preparing"] == 0
    path.write_text(original.replace('"old"', '"new"'))
    await host.reload("quiet")
    assert (
        record.generation > gen
        and await host.command_registry.get("v").handler() == "new"
    )
    with pytest.raises(PermissionError):
        await saved()
    del saved
    await asyncio.sleep(0)
    gc.collect()
    assert old() is None
    staged_name = record.instance.__class__.__module__
    await host.disable("quiet")
    assert staged_name not in sys.modules and not host.catalog_status["objects"]


async def test_shutdown_revokes_pending_activation_and_never_enables_it(host, tmp_path):
    make_plugin(tmp_path, "slow", EXAMPLE, config={"wait": True})
    await host.discover([tmp_path])
    await host.load("slow")
    p = host.get_record("slow").instance
    starting = asyncio.create_task(host.enable("slow"))
    async with asyncio.timeout(2):
        while not hasattr(p, "entered"):
            await asyncio.sleep(0)
        await p.entered.wait()
        await host.shutdown_all()
    assert starting.cancelled() and not p.started.is_set()
    assert not host.catalog_status["preparing"] and not host.catalog_status["active"]
    with pytest.raises(PluginStateError):
        await host.enable("slow")


async def test_dynamic_update_failure_keeps_original_and_owned_handles(host, tmp_path):
    make_plugin(tmp_path, "publish", EXAMPLE)
    await host.discover([tmp_path])
    await host.enable("publish")
    record = host.get_record("publish")
    api = record.instance.api
    version = api.catalog_version
    active = host.tool_registry.get("work")
    with pytest.raises(ValueError):
        api.register_tool("work", "bad", {"type": "array"}, AsyncMock())
    assert host.tool_registry.get("work") is active and api.catalog_version == version
    assert await active.handler() == "tool"
    before = host.catalog_status["entries"]
    record.instance.sub.unsubscribe()
    record.instance.sub.unsubscribe()
    assert host.catalog_status["entries"] == before - 1
    assert not host.handler_registry._handlers
    old = api.register_webhook_endpoint("another", AsyncMock())
    assert host.catalog_status["entries"] == before
    old.unsubscribe()
    assert host.catalog_status["entries"] == before - 1


async def test_immutable_capabilities_and_native_route_authority(host, tmp_path):
    make_plugin(
        tmp_path,
        "minimal",
        """
    class Example(Plugin):
        async def on_load(self):
            self.manifest.permissions.plugin_data.write=True
            self.api.register_tool("data","read",{},self.read)
        async def read(self):
            return "allowed"
    """,
        permissions={},
    )
    await host.discover([tmp_path])
    await host.enable("minimal")
    api = host.get_record("minimal").instance.api
    with pytest.raises(PermissionError):
        await api.plugin_data_set("bad", "denied")
    with pytest.raises(PermissionError):
        await api.call_plugin_service(
            "todo:tasks.v1", "list", {}, actor_account_key="forged"
        )
    assert not hasattr(api, "_event_bus")
    before = host.tool_registry.get("data")
    assert await before.handler() == "allowed"
    host.catalog.core.revoke(api._calls.lease)
    assert host.tool_registry.get("data") is None and not host.tool_registry.all()
    with pytest.raises(PermissionError):
        await before.handler()


async def test_declared_subscription_scope_precedes_activation(host, tmp_path):
    make_plugin(
        tmp_path,
        "overreach",
        EXAMPLE,
        capabilities={"subscribes_to": ["MessageReceived"]},
    )
    await host.discover([tmp_path])
    await host.enable("overreach")
    assert host.get_record("overreach").state == PluginState.ERROR
    assert not host.catalog_status["entries"] and not host.catalog_status["active"]


def test_doctor_reports_import_free_inventory_and_requires_native_binding(
    tmp_path, monkeypatch
):
    from typer.testing import CliRunner

    from nahida_bot.cli import app
    from nahida_bot.core.config import Settings
    from nahida_bot.plugins.plugin_preflight import catalog_checks

    monkeypatch.chdir(tmp_path)
    module = make_plugin(
        tmp_path,
        "scan",
        """
    import nahida_bot.core.app
    raise RuntimeError("doctor must not execute this")
    """,
    )
    rows = catalog_checks(
        Settings(plugin_paths=[str(tmp_path)], discover_builtin_channels=False)
    )
    assert any(
        name == "Plugin scan" and "internal imports" in detail
        for name, _, detail in rows
    )
    assert module not in sys.modules
    monkeypatch.setitem(sys.modules, "nahida_exec_native", None)
    monkeypatch.setenv("NAHIDA_RUNTIME_PATH", str(tmp_path / "missing"))
    config = tmp_path / "test.yaml"
    config.write_text("agent_runtime:\n  plugin_backend: rust\nplugin_paths: []\n")
    result = CliRunner().invoke(
        app, ["doctor", "--runtime", "python", "--config-yaml", str(config)]
    )
    assert result.exit_code == 1
    assert "M5 plugin" in result.output and "FAIL" in result.output


async def test_cleanup_does_not_remove_unrelated_module_when_import_denied(
    host, tmp_path
):
    import types

    make_plugin(tmp_path, "unapproved", "", entrypoint="types:Foreign")
    host.trusted_plugin_ids = frozenset()
    await host.discover([tmp_path])
    with pytest.raises(PluginLoadError):
        await host.load("unapproved")
    await host.shutdown_all()
    assert sys.modules["types"] is types


async def test_late_delivery_guard_checks_call_after_observer_yields(host, tmp_path):
    from nahida_bot.core.events import MessageSending

    make_plugin(
        tmp_path,
        "notifier",
        """
    from nahida_bot_sdk import OutboundMessage
    class Example(Plugin):
        async def on_load(self):
            self.api.register_tool("notify","dispatch",{},self.notify)
        async def notify(self):
            return await self.api.send_message("test",OutboundMessage(text="never"),channel="test")
    """,
    )
    await host.discover([tmp_path])
    await host.enable("notifier")
    plugin = host.get_record("notifier").instance
    send = AsyncMock(return_value="unwanted")
    host._channel_registry.register(
        SimpleNamespace(channel_id="test", send_message=send)
    )

    async def revoke(_event, _context):
        assert plugin.api.unregister_tool("notify")

    host._event_bus.subscribe(MessageSending, revoke)
    with pytest.raises(PermissionError):
        await host.tool_registry.get("notify").handler()
    send.assert_not_awaited()
    assert not host.catalog_status["calls"]


async def test_tool_failures_and_invalid_values_have_bounded_diagnostics(
    host, tmp_path
):
    from nahida_bot.agent.providers import ToolCall
    from nahida_bot.plugins.plugin_calls import PluginCallbackError
    from nahida_bot.plugins.tool_executor import RegistryToolExecutor

    make_plugin(
        tmp_path,
        "malformed",
        """
    class Example(Plugin):
        async def on_load(self):
            self.api.register_tool("bad","bad",{},self.bad)
        async def bad(self,why):
            if why=="huge":return "x"*(4*1024*1024+1)
            if why=="throw":raise RuntimeError("private error text")
            return object()
    """,
    )
    await host.discover([tmp_path])
    await host.enable("malformed")
    executor = RegistryToolExecutor(host.tool_registry)
    for why, code in (
        ("huge", "plugin_result_oversized"),
        ("throw", "plugin_handler_failed"),
        ("type", "plugin_result_invalid"),
    ):
        result = await executor.execute(ToolCall("call", "bad", {"why": why}))
        assert result.error_code == code and "private error text" not in str(result)
    with pytest.raises(PluginCallbackError):
        await host.tool_registry.get("bad").handler(why="type")
    assert not host.catalog_status["calls"]


def test_python_catalog_view_preserves_native_registration_order():
    from nahida_bot.plugins.catalog import NativeCatalog

    require_m5()
    catalog = NativeCatalog()
    first = catalog.core.prepare("first", "1", [])
    second = catalog.core.prepare("second", "1", [])
    # Preparation and publication may complete in different orders.
    catalog.core.publish(second, 0, [("command", "second", 17, bytes(32))])
    catalog.core.publish(first, 1, [("command", "first", 4, bytes(32))])
    assert [row[0] for row in catalog.core.entries("command")] == ["second", "first"]
    assert list(catalog.view("command")) == ["second", "first"]


def test_python_capability_conversion_precedes_native_mutable_borrow():
    core = require_m5().PluginCatalog()
    observed = []

    class Capabilities(list):
        def __iter__(self):
            observed.append(core.version)
            return super().__iter__()

    lease = core.prepare("observe", "1", Capabilities(["read"]))
    assert observed == [0]
    core.check_preparing(lease, "read")
    assert core.revoke(lease)
