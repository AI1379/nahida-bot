"""Real memory writes must retain the original tool authority until commit."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
from nahida_bot.core.task_runtime.permits import dispatch_context
from nahida_bot.core.task_runtime.postprocess import PostprocessQueue
from tests import test_m5_ports
from tests.test_m5_edges import ALICE, CHAT, acting, identity

host = test_m5_ports.host
METHODS = {
    "memory_store": "INSERT INTO memory_items",
    "memory_update": "INSERT INTO memory_items",
    "clear_session": "DELETE FROM memory_turns",
    "set_session_model": "UPDATE sessions SET metadata_json",
    "update_runtime_settings": "UPDATE sessions SET metadata_json",
    "start_new_session": "INSERT INTO sessions",
}


@pytest.fixture
async def writer(host):
    memory = SQLiteMemoryStore(host.db)
    router = host.app.message_router
    router.memory = memory
    router.active = CHAT
    router.get_active_session_id = lambda _: router.active
    router.set_active_session = lambda _, sid: setattr(router, "active", sid)
    maintenance = host.app.memory_postprocessor = PostprocessQueue()
    slot = SimpleNamespace(id="provider", default_model="default")
    host.manager.set_runtime_services(
        memory_store=memory,
        provider_manager=SimpleNamespace(
            resolve_model_selection=lambda model: (slot, model)
        ),
    )
    await memory.ensure_session(CHAT)
    await memory._repo.append_turn(
        CHAT, role="user", content="old turn", keywords=["old"]
    )
    api = await test_m5_ports.enable(host, test_m5_ports.BUILTIN)
    with acting(identity(ALICE)):
        old_item = await api.memory_store("title", "old value")
    assert old_item
    args = {
        "memory_store": ("title", "new item"),
        "memory_update": (old_item, "replaced"),
        "memory_archive": (old_item,),
        "clear_session": (CHAT,),
        "set_session_model": (CHAT, "new-model"),
        "update_runtime_settings": (CHAT, {"reasoning": {"show": True}}),
        "start_new_session": (identity(ALICE).chat_address,),
    }

    async def run(method):
        return str(await getattr(api, method)(*args[method]))

    api.register_tool("change", "mutate", {}, run)
    handle = host.manager.tool_registry.get("change").handler
    stop = asyncio.Event()

    async def call(method):
        with acting(identity(ALICE)), dispatch_context(None, 1, ALICE, CHAT, stop, []):
            return await handle(method)

    try:
        yield SimpleNamespace(
            call=call,
            api=api,
            router=router,
            memory=memory,
            maintenance=maintenance,
            db=host.db,
            stop=stop,
        )
    finally:
        await maintenance.close()


async def snapshot(db):
    tables = (
        "sessions",
        "memory_turns",
        "memory_keywords",
        "memory_items",
        "memory_item_fts",
        "memory_revision",
    )
    return {
        table: [
            tuple(row)
            for row in await db.fetch_all(f"SELECT * FROM {table} ORDER BY rowid")
        ]
        for table in tables
    }


async def unchanged(writer, before):
    assert not writer.db.db.in_transaction and not writer.db.write_lock.locked()
    assert writer.router.active == CHAT
    assert await snapshot(writer.db) == before
    # Independent maintenance remains available after the rejected call.
    await writer.memory.ensure_session("independent")
    assert not writer.db.db.in_transaction
    assert (await writer.db.fetch_one("PRAGMA quick_check"))[0] == "ok"


@pytest.mark.parametrize("method", METHODS)
async def test_live_memory_actions_and_archive_policy(writer, method):
    before = await snapshot(writer.db)
    assert await writer.call("memory_archive") == "False"
    assert await snapshot(writer.db) == before
    result = await writer.call(method)
    assert result not in ("None", "False")
    assert await snapshot(writer.db) != before
    if method == "start_new_session":
        assert writer.router.active == result != CHAT


@pytest.mark.parametrize("method", METHODS)
async def test_plugin_write_revoked_while_waiting_on_the_sqlite_writer(
    writer, method, monkeypatch
):
    db = writer.db
    before = await snapshot(db)
    reached, proceed, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    acquire = db.write_lock.acquire

    async def contend():
        reached.set()
        await proceed.wait()
        waiting.set()
        return await acquire()

    # The update path first reads the visible version. Hold the actual DB lock
    # only once that lookup has completed, to avoid blocking the read as well.
    with monkeypatch.context() as patch:
        patch.setattr(db.write_lock, "acquire", contend)
        task = asyncio.create_task(writer.call(method))
        try:
            await asyncio.wait_for(reached.wait(), 3)
            patch.setattr(db.write_lock, "acquire", acquire)
            async with db.write_lock:
                proceed.set()
                await asyncio.wait_for(waiting.wait(), 3)
                assert writer.api.unregister_tool("change")
            with pytest.raises(PermissionError):
                await asyncio.wait_for(task, 3)
        finally:
            proceed.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    await unchanged(writer, before)


@pytest.mark.parametrize("method,prefix", METHODS.items())
async def test_revocation_after_sql_rolls_back_the_complete_memory_action(
    writer, method, prefix, monkeypatch
):
    db = writer.db
    before = await snapshot(db)
    execute = db.execute

    async def revoke(sql, *args):
        cursor = await execute(sql, *args)
        if sql.lstrip().startswith(prefix):
            writer.stop.set()
        return cursor

    with monkeypatch.context() as patch:
        patch.setattr(db, "execute", revoke)
        with pytest.raises(PermissionError):
            await writer.call(method)
    assert writer.stop.is_set()
    await unchanged(writer, before)


@pytest.mark.parametrize("method", ["memory_store", "memory_update"])
async def test_memory_maintenance_barrier_rechecks_before_reading_or_writing(
    writer, method, monkeypatch
):
    before = await snapshot(writer.db)
    entered = asyncio.Event()
    barrier = writer.maintenance.mutation

    @asynccontextmanager
    async def contend():
        entered.set()
        async with barrier():
            yield

    monkeypatch.setattr(writer.maintenance, "mutation", contend)
    async with barrier():
        task = asyncio.create_task(writer.call(method))
        await asyncio.wait_for(entered.wait(), 3)
        writer.stop.set()
    with pytest.raises(PermissionError):
        await asyncio.wait_for(task, 3)
    await unchanged(writer, before)


async def test_session_metadata_rechecked_between_read_and_update(writer, monkeypatch):
    before = await snapshot(writer.db)
    read = writer.memory._repo.get_session_metadata
    execute = writer.db.execute
    updates = []

    async def revoke(sid):
        state = await read(sid)
        writer.stop.set()
        return state

    async def observe(sql, *args):
        if sql.startswith("UPDATE sessions"):
            updates.append(sql)
        return await execute(sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(writer.memory._repo, "get_session_metadata", revoke)
        patch.setattr(writer.db, "execute", observe)
        with pytest.raises(PermissionError):
            await writer.call("set_session_model")
    assert not updates
    await unchanged(writer, before)


async def test_new_session_cannot_overwrite_a_newer_switch(writer, monkeypatch):
    before = await snapshot(writer.db)
    execute = writer.db.execute

    async def switched(sql, *args):
        cursor = await execute(sql, *args)
        if sql.startswith("INSERT INTO sessions"):
            writer.router.active = CHAT + ":newer"
        return cursor

    monkeypatch.setattr(writer.db, "execute", switched)
    with pytest.raises(PermissionError):
        await writer.call("start_new_session")
    assert writer.router.active == CHAT + ":newer"
    assert await snapshot(writer.db) == before
