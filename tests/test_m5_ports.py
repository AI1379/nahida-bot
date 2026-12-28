"""P1 host-operation checks for bundled plugins, with no real external calls."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from nahida_bot.agent.providers.router import ModelRouter
from nahida_bot.agent.storage.manager import DocumentStoreManager
from nahida_bot.core.channel_registry import ChannelRegistry
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.config import Settings
from nahida_bot.core.context import SessionContext, current_session
from nahida_bot.core.events import EventBus, EventContext
from nahida_bot.core.exec_state import ExecResult
from nahida_bot.core.tasks import TaskManager
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.sqlite_plugin_data_repo import (
    SQLitePluginDataRepository,
)
from nahida_bot.identity.authorization import AuthorizationGate
from nahida_bot.plugins.catalog import require_plugin_native
from nahida_bot.plugins.m5_ports import ExecPort
from nahida_bot.plugins.manager import PluginManager, PluginState
from tests.test_builtin_commands_plugin import _FakeScheduler, _inbound
from tests.test_knowledge_base_plugin import _ProviderManager

BUILTIN = "builtin-commands"
KB = "knowledge_base"
PLUGINS = Path(__file__).resolve().parents[1] / "nahida_bot" / "plugins"


@pytest.fixture
async def host(tmp_path):
    try:
        require_plugin_native()
    except RuntimeError:
        if os.environ.get("NAHIDA_REQUIRE_M5") == "1":
            raise
        pytest.skip("M5 wheel required")
    db = DatabaseEngine(tmp_path / "host.db")
    await db.initialize()
    docs = DocumentStoreManager(db, storage_dir=tmp_path / "collections")
    tracker = SimpleNamespace(get=Mock(return_value=None))
    router = SimpleNamespace(
        _runner=SimpleNamespace(run_tracker=tracker),
        control_group_work=Mock(return_value=None),
        invalidate_session=Mock(),
        steer_message=AsyncMock(return_value="queued"),
    )
    app = SimpleNamespace(
        _authorization_gate=AuthorizationGate(frozenset({"account:admin"})),
        message_router=router,
        desktop_control_service=SimpleNamespace(
            pomodoro=AsyncMock(), exec=AsyncMock(), screenshot=AsyncMock()
        ),
        desktop_announcement_service=SimpleNamespace(announce=AsyncMock()),
    )
    bus = EventBus(EventContext(app=app, settings=Settings(), logger=Mock()))
    tasks = TaskManager()
    scheduler = _FakeScheduler()
    runner = SimpleNamespace(
        default_timeout_seconds=15,
        max_timeout_seconds=30,
        memory_limit_mb=200,
        resolve_tool_timeout=lambda n: n or 15,
        run=AsyncMock(
            return_value=ExecResult(
                0, stdout="fixture", started=True, cleanup_succeeded=True
            )
        ),
    )
    data = SQLitePluginDataRepository(db)
    manager = PluginManager(
        bus,
        plugin_backend="rust",
        channel_registry=ChannelRegistry(),
        plugin_data_repo=data,
        scheduler_service=scheduler,
        model_router=ModelRouter(_ProviderManager()),
        exec_runner=runner,
        orchestration_service=SimpleNamespace(list_tasks=AsyncMock(return_value=[])),
        task_manager=tasks,
    )
    manager.set_runtime_services(document_store_manager=docs)
    try:
        await manager.discover([PLUGINS])
        yield SimpleNamespace(
            manager=manager,
            app=app,
            db=db,
            docs=docs,
            data=data,
            runner=runner,
            scheduler=scheduler,
        )
    finally:
        await manager.shutdown_all()
        await tasks.shutdown(timeout=1)
        await bus.shutdown(timeout=1)
        await docs.shutdown()
        await db.close()


async def enable(host, owner):
    await host.manager.enable(owner)
    record = host.manager.get_record(owner)
    assert record.state is PluginState.ENABLED, record.error_message
    return record.api_bridge


def context(actor):
    return SessionContext(
        platform="telegram",
        chat_id="c1",
        session_id="telegram:private:c1",
        sender_account_key="account:alias",
        authenticated_account_key=actor,
        chat_address=ChatAddress("telegram", "private", "c1"),
    )


async def test_builtin_executor_router_and_services_only_offer_guarded_operations(host):
    api = await enable(host, BUILTIN)
    runner = api.exec_runner
    assert isinstance(runner, ExecPort) and runner is not host.runner
    assert runner.max_timeout_seconds == 30 and not hasattr(runner, "close")
    tool = host.manager.tool_registry.get("exec")
    assert tool.parameters["properties"]["timeout"]["maximum"] == 30
    result = await tool.handler(command="fixture-only")
    assert "fixture" in result and host.runner.run.await_count == 1
    assert host.runner.run.await_args.kwargs["timeout"] == 15
    router = api.message_router
    assert not hasattr(router, "_runner") and not hasattr(router, "stop")
    stop = host.manager.command_registry.get("stop")
    assert "No active agent run" in await stop.handler(
        args="", inbound=_inbound(), session_id="telegram:private:c1"
    )
    host.app.message_router._runner.run_tracker.get.assert_called_once()
    announce = api.desktop_announcement_service.announce
    tasks = api.orchestration_service.list_tasks
    assert await tasks("test") == []
    assert not hasattr(api.orchestration_service, "shutdown")
    saved = runner.run
    await host.manager.disable(BUILTIN)
    await enable(host, BUILTIN)
    with pytest.raises(PermissionError):
        await saved("stale", timeout=1, cwd=None, env=None)
    with pytest.raises(PermissionError):
        await announce(message="stale")
    with pytest.raises(PermissionError):
        await tasks("test")
    with pytest.raises(PermissionError):
        router.invalidate_session("test")
    with pytest.raises(PermissionError):
        await tool.handler(command="stale")
    assert host.runner.run.await_count == 1
    host.app.desktop_announcement_service.announce.assert_not_awaited()
    host.app.message_router.invalidate_session.assert_not_called()


async def test_exact_cron_script_is_reviewed_with_authenticated_actor(host):
    api = await enable(host, BUILTIN)
    assert not hasattr(api, "_event_bus")
    assert not hasattr(api.scheduler_service, "_repo")
    assert not hasattr(api.scheduler_service, "start")
    create = host.manager.tool_registry.get("cron_create").handler
    params = dict(
        prompt="synthetic",
        mode="interval",
        interval_seconds=120,
        executor_type="script_then_agent",
        script_command="offline",
        script_working_dir="work",
    )
    for actor in ["account:user", "account:admin"]:
        token = current_session.set(context(actor))
        try:
            result = await create(**params)
        finally:
            current_session.reset(token)
        if actor == "account:user":
            assert (
                "requires admin authorization" in result and not host.scheduler.created
            )
        else:
            assert "Scheduled task created" in result
            assert host.scheduler.created["sender_account_key"] == actor
            assert host.scheduler.created["script_command"] == "offline"


async def test_pomodoro_is_restricted_and_inflight_result_expires_on_disable(host):
    api = await enable(host, "nahida.pomodoro")
    service = api.desktop_control_service
    assert not hasattr(service, "exec") and not hasattr(service, "screenshot")
    started, release = asyncio.Event(), asyncio.Event()

    async def wait():
        started.set()
        await release.wait()
        return "late"

    host.app.desktop_control_service.pomodoro.side_effect = wait
    pending = asyncio.create_task(service.pomodoro())
    await asyncio.wait_for(started.wait(), 2)
    await host.manager.disable("nahida.pomodoro")
    release.set()
    with pytest.raises(PermissionError):
        await pending


async def test_kb_split_storage_and_vector_index_stay_inside_host(host, tmp_path):
    host.manager.apply_config(
        KB,
        dict(
            embedding=dict(
                enabled=True, model="kb-embed", dimensions=4, embed_after_import=False
            ),
            retrieval=dict(vector_enabled=True, vector_backend="sqlite-vec"),
        ),
    )
    await host.data.set(KB, "kb_collections", {"initial": {}})
    api = await enable(host, KB)
    collections = api.get_document_store_manager()
    for name in ("_engine", "engine", "engine_for", "shutdown", "collection_db_path"):
        assert not hasattr(collections, name)
    assert collections.list_collections() == ["initial"]
    plugin = host.manager.get_record(KB).instance
    count = await plugin.import_content(
        "docs", source_id="Sample", content="Durable knowledge"
    )
    assert count > 0
    hits = await plugin.search_documents("docs", "knowledge")
    assert hits
    index = plugin._vector_indexes["docs"]
    assert index and await index.count() > 0
    assert not hasattr(index, "_engine")
    store = collections.get("docs")
    assert not hasattr(store, "_repo") and not hasattr(store, "db")
    path = tmp_path / "collections" / "docs.db"
    assert path.is_file()
    assert not await host.db.fetch_one(
        "SELECT 1 FROM sqlite_master WHERE name='kb_docs_embedding_vec'"
    )
    with pytest.raises(ValueError):
        await collections.create("../escape")
    assert not (tmp_path / "escape.db").exists()
    old_read = store.count
    old_write = store.put
    await plugin.delete_collection("docs")
    assert not path.exists()
    await plugin.create_collection("docs")
    with pytest.raises(PermissionError):
        await old_write("stale", "x")
    assert await collections.get("docs").count() == 0
    with pytest.raises(PermissionError):
        await old_read()
    with pytest.raises(PermissionError):
        await index.search([1.0] * 4)
    old_model = api.get_model_router().resolve_for_task(
        "embedding", explicit="kb-embed"
    )
    assert not hasattr(old_model.slot.provider, "chat")
    embed = old_model.slot.provider.embed_texts
    with pytest.raises(PermissionError):
        await embed(["x"], model="different")
    with pytest.raises(PermissionError):
        api.get_model_router().resolve_for_task("other", explicit="kb-embed")
    await host.manager.disable(KB)
    await enable(host, KB)
    with pytest.raises(PermissionError):
        await embed(["x"], model="kb-embed")
    with pytest.raises(PermissionError):
        collections.list_collections()


async def test_kb_preparation_cannot_start_jobs_and_shutdown_drains_overlaps(host):
    host.manager.apply_config(KB, dict(dream_promotion=dict(enabled=True)))
    await host.manager.load(KB)
    record = host.manager.get_record(KB)
    api = record.api_bridge
    collections = api.get_document_store_manager()
    with pytest.raises(PermissionError):
        await collections.get_or_create("not_persisted")
    assert not host.docs.list_collections()
    plugin = record.instance
    original = plugin.on_enable
    observed = []

    async def before_commit():
        observed.append(plugin._dream_promotion_task)
        await original()

    plugin.on_enable = before_commit
    await enable(host, KB)
    assert observed == [None]
    dream = plugin._dream_promotion_task
    assert dream and not dream.done()
    started = asyncio.Event()
    seen = []

    async def block(*args, **kwargs):
        seen.append(current_session.get())
        if len(seen) == 2:
            started.set()
        await asyncio.Event().wait()

    plugin._refresh_embeddings_after_import = block
    token = current_session.set(context("account:private"))
    try:
        for _ in range(2):
            plugin._start_background_embedding("same", object(), 1)
        await asyncio.wait_for(started.wait(), 2)
    finally:
        current_session.reset(token)
    jobs = tuple(plugin._embedding_tasks)
    assert len(jobs) == 2 and seen == [None, None]
    await host.manager.disable(KB)
    assert dream.done() and all(job.done() for job in jobs)
    assert not plugin._embedding_tasks
