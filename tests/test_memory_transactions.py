"""D1 — failed durable memory writes must never leak via a later commit."""

import asyncio
import sqlite3
from contextlib import closing

import pytest

from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.sqlite_memory_repo import SQLiteMemoryRepository


async def _append(repo, item_id):
    return await repo.append_memory_item(
        item_id=item_id,
        scope_type="session",
        scope_id="demo",
        kind="fact",
        title="test",
        content="fixture",
        status="active",
        confidence=1.0,
        importance=0.5,
        sensitivity="public",
        source="test",
        evidence=None,
        metadata={"replaces_item_id": "original"},
        title_index="test",
        content_index="fixture",
    )


def _counts(reader):
    return reader.execute(
        "SELECT (SELECT count(*) FROM memory_items), "
        "(SELECT count(*) FROM memory_item_fts WHERE memory_item_fts MATCH 'fixture'), "
        "(SELECT revision FROM memory_revision)"
    ).fetchone()


async def test_d1_fts_failure_cannot_leak_into_unrelated_commit(tmp_path):
    path = tmp_path / "memory.db"
    engine = DatabaseEngine(path)
    await engine.initialize()
    repo = SQLiteMemoryRepository(engine)

    def deny_index(action, table, *_):
        if action == sqlite3.SQLITE_INSERT and table == "memory_item_fts":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        with closing(sqlite3.connect(path)) as reader:
            await engine.db.set_authorizer(deny_index)
            with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
                await _append(repo, "failed")
            await engine.db.set_authorizer(None)
            assert _counts(reader) == (0, 0, 0)
            await repo.ensure_session("unrelated")
            assert _counts(reader) == (0, 0, 0)
            await _append(repo, "valid")
            assert _counts(reader) == (1, 1, 1)
    finally:
        await engine.close()


@pytest.mark.parametrize("boundary", ["BEGIN", "INSERT INTO memory_items"])
async def test_d1_cancelled_write_releases_clean_connection(
    tmp_path, monkeypatch, boundary
):
    path = tmp_path / "memory.db"
    engine = DatabaseEngine(path)
    await engine.initialize()
    repo = SQLiteMemoryRepository(engine)
    execute = engine.execute
    rollback = engine.db.rollback
    reached = asyncio.Event()
    rolling_back = asyncio.Event()
    finish = asyncio.Event()

    async def pause(sql, *args):
        cursor = await execute(sql, *args)
        if sql.startswith(boundary):
            reached.set()
            await asyncio.Event().wait()
        return cursor

    async def pause_rollback():
        rolling_back.set()
        await finish.wait()
        await rollback()

    try:
        monkeypatch.setattr(engine, "execute", pause)
        monkeypatch.setattr(engine.db, "rollback", pause_rollback)
        task = asyncio.create_task(_append(repo, "cancelled"))
        try:
            await asyncio.wait_for(reached.wait(), 2)
            task.cancel()
            await asyncio.wait_for(rolling_back.wait(), 2)
            task.cancel()
            assert engine.write_lock.locked()
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        finally:
            finish.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not engine.write_lock.locked()
        assert not engine.db.in_transaction
        await repo.ensure_session("unrelated")
        with closing(sqlite3.connect(path)) as reader:
            assert _counts(reader) == (0, 0, 0)
    finally:
        await engine.close()


async def test_d1_same_engine_readers_do_not_observe_uncommitted_memory(
    tmp_path, monkeypatch
):
    path = tmp_path / "memory.db"
    engine = DatabaseEngine(path)
    await engine.initialize()
    writer = SQLiteMemoryRepository(engine)
    reader = SQLiteMemoryRepository(engine)
    before_fts, release = asyncio.Event(), asyncio.Event()
    execute = engine.execute

    async def fail_fts(sql, *args):
        if sql.startswith("INSERT INTO memory_item_fts"):
            before_fts.set()
            await release.wait()
            raise sqlite3.OperationalError("injected index failure")
        return await execute(sql, *args)

    async def counts():
        scope = dict(scope_type="session", scope_id="demo")
        return (
            len(await reader.list_memory_items(**scope)),
            len(await reader.search_memory_items("fixture", **scope)),
            await reader.get_memory_revision(),
        )

    monkeypatch.setattr(engine, "execute", fail_fts)
    writing = asyncio.create_task(_append(writer, "temporary"))
    tasks = [writing]
    try:
        await asyncio.wait_for(before_fts.wait(), 3)
        with closing(sqlite3.connect(path)) as external:
            assert _counts(external) == (0, 0, 0)
        reading = asyncio.create_task(counts())
        tasks.append(reading)
        await asyncio.wait([reading], timeout=0.3)
        release.set()
        with pytest.raises(sqlite3.OperationalError, match="injected"):
            await writing
        assert await counts() == (0, 0, 0)
        assert await asyncio.wait_for(reading, 2) == (0, 0, 0)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.close()


async def test_d1_failed_turn_keyword_write_rolls_back(tmp_path):
    path = tmp_path / "turns.db"
    engine = DatabaseEngine(path)
    await engine.initialize()
    repo = SQLiteMemoryRepository(engine)

    def deny_keyword_insert(action, table, *_):
        if action == sqlite3.SQLITE_INSERT and table == "memory_keywords":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        await repo.ensure_session("sample")
        await engine.db.set_authorizer(deny_keyword_insert)
        with pytest.raises(sqlite3.DatabaseError):
            await repo.append_turn(
                "sample", role="user", content="fixture", keywords=["fixture"]
            )
        await engine.db.set_authorizer(None)
        assert not engine.db.in_transaction
        assert await repo.get_recent_turns("sample") == []
        await repo.ensure_session("unrelated")
        with closing(sqlite3.connect(path)) as outside:
            assert _counts(outside)[:1] == (0,)
            row = outside.execute(
                "SELECT (SELECT COUNT(*) FROM memory_turns), "
                "(SELECT COUNT(*) FROM memory_keywords)"
            ).fetchone()
            assert row == (0, 0)
    finally:
        await engine.close()
