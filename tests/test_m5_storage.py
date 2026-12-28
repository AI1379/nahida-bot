"""M5 storage fences at SQLite lock, read and commit boundaries."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from nahida_bot.core.task_runtime.permits import dispatch_context
from nahida_bot.db.repositories.sqlite_plugin_secret_repo import (
    SQLitePluginSecretRepository,
)
from nahida_bot.plugins.manifest import PluginManifest
from tests import test_m5_catalog
from tests.test_api_bridge import _api
from tests.test_m5_edges import ALICE, CHAT, acting, identity, load

host = test_m5_catalog.host

PERMISSIONS = {
    "plugin_data": {"read": True, "write": True},
    "plugin_secrets": {"read": True, "write": True},
}
WRITES = (
    ("plugin_data_set", ("new",)),
    ("plugin_data_delete", ()),
    ("plugin_data_compare_and_set", ("old", "new")),
    ("plugin_secret_set", ("new",)),
    ("plugin_secret_delete", ()),
)


@pytest.fixture
async def writer(host, tmp_path):
    db = host._plugin_data_repo._engine
    host.set_runtime_services(plugin_secret_repo=SQLitePluginSecretRepository(db))
    plugin = await load(
        host,
        tmp_path,
        """
        class Example(Plugin):
            async def on_load(self):
                self.api.register_tool("write", "save", {}, self.write)
            async def write(self, method, args):
                await getattr(self.api, method)("key", *args)
                return "ok"
        """,
        permissions=PERMISSIONS,
    )
    await plugin.api.plugin_data_set("key", "old")
    await plugin.api.plugin_secret_set("key", "old")
    return db, plugin.api, host.tool_registry.get("write").handler


async def unchanged(db, api):
    assert not db.db.in_transaction and not db.write_lock.locked()
    # Another writer's commit must never include a cancelled operation.
    assert await api.plugin_data_compare_and_set("next", None, "fresh")
    assert await api.plugin_data_get("key") == "old"
    assert await api.plugin_secret_get("key") == "old"


@pytest.mark.parametrize("method,args", WRITES)
@pytest.mark.parametrize("revoke", ["route", "stop"])
async def test_write_waiting_for_lock_rechecks_grant(
    writer, monkeypatch, method, args, revoke
):
    db, api, handler = writer
    stop = asyncio.Event()
    waiting = asyncio.Event()
    acquire = db.write_lock.acquire

    async def contend():
        waiting.set()
        return await acquire()

    before = db.db.total_changes
    with acting(identity(ALICE)), dispatch_context(None, 1, ALICE, CHAT, stop, []):
        async with db.write_lock:
            monkeypatch.setattr(db.write_lock, "acquire", contend)
            task = asyncio.create_task(handler(method, args))
            await asyncio.wait_for(waiting.wait(), 2)
            if revoke == "route":
                assert api.unregister_tool("write")
            else:
                stop.set()
        with pytest.raises(PermissionError):
            await asyncio.wait_for(task, 2)
    assert db.db.total_changes == before
    await unchanged(db, api)


async def test_revocation_while_acquiring_sqlite_transaction_prevents_dml(
    writer, monkeypatch
):
    db, api, handler = writer
    execute = db.execute
    before = db.db.total_changes

    async def withdraw(sql, *parameters):
        cursor = await execute(sql, *parameters)
        if sql.startswith("BEGIN"):
            assert api.unregister_tool("write")
        return cursor

    with monkeypatch.context() as patch:
        patch.setattr(db, "execute", withdraw)
        with pytest.raises(PermissionError):
            await handler("plugin_data_set", ("new",))
    assert db.db.total_changes == before
    await unchanged(db, api)


async def test_cas_rechecks_after_read_before_issuing_write(writer, monkeypatch):
    db, api, handler = writer
    fetch = db.fetch_one
    before = db.db.total_changes

    async def withdraw(*args):
        row = await fetch(*args)
        assert api.unregister_tool("write")
        return row

    with monkeypatch.context() as patch:
        patch.setattr(db, "fetch_one", withdraw)
        with pytest.raises(PermissionError):
            await handler("plugin_data_compare_and_set", ("old", "new"))
    assert db.db.total_changes == before
    await unchanged(db, api)


async def cancel_here():
    task = asyncio.current_task()
    assert task is not None
    task.cancel()
    await asyncio.sleep(0)


@pytest.mark.parametrize("method,args", WRITES)
@pytest.mark.parametrize("interrupt", ["route", "cancel"])
async def test_uncommitted_sql_is_rolled_back(
    writer, monkeypatch, method, args, interrupt
):
    db, api, handler = writer
    execute = db.execute
    before = db.db.total_changes

    async def pause(sql, *parameters):
        cursor = await execute(sql, *parameters)
        if sql.lstrip().startswith(("INSERT", "DELETE")):
            assert db.db.in_transaction
            if interrupt == "route":
                assert api.unregister_tool("write")
            else:
                await cancel_here()
        return cursor

    with monkeypatch.context() as patch:
        patch.setattr(db, "execute", pause)
        error = PermissionError if interrupt == "route" else asyncio.CancelledError
        with pytest.raises(error):
            await handler(method, args)
    assert db.db.total_changes == before + 1
    await unchanged(db, api)


async def test_cas_commit_survives_cancelled_receipt(writer, monkeypatch):
    db, api, handler = writer
    commit = db.db.commit
    before = db.db.total_changes

    async def lose_receipt():
        await commit()
        await cancel_here()

    with monkeypatch.context() as patch:
        patch.setattr(db.db, "commit", lose_receipt)
        with pytest.raises(asyncio.CancelledError):
            await handler("plugin_data_compare_and_set", ("old", "new"))
    assert not db.db.in_transaction and not db.write_lock.locked()
    assert await api.plugin_data_get("key") == "new"
    assert not await api.plugin_data_compare_and_set("key", "old", "other")
    assert db.db.total_changes == before + 1


async def test_python_sdk_preserves_repository_call_signature(tmp_path):
    manifest = PluginManifest.model_validate(
        dict(
            id="sample",
            name="Sample",
            version="1.0",
            entrypoint="p:P",
            permissions=PERMISSIONS,
        )
    )
    api, *_ = _api(tmp_path, manifest=manifest)
    data = AsyncMock()
    secrets = AsyncMock()
    api._plugin_data_repo = data
    api._plugin_secret_repo = secrets
    for name, args in WRITES:
        await getattr(api, name)("key", *args)
    data.set.assert_awaited_once_with("sample", "key", "new")
    data.delete.assert_awaited_once_with("sample", "key")
    data.compare_and_set.assert_awaited_once_with("sample", "key", "old", "new")
    secrets.set.assert_awaited_once_with("sample", "key", "new")
    secrets.delete.assert_awaited_once_with("sample", "key")
