"""Offline review checks. Cases express expected postconditions. Use disposable SQLite only."""

import asyncio
import sqlite3
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from nahida_bot.agent.memory.dreaming import MemoryDreamingService
from nahida_bot.agent.memory.models import ConversationTurn
from nahida_bot.agent.memory.service import MemoryService
from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
from nahida_bot.agent.storage.embedding import HashEmbeddingProvider
from nahida_bot.core.config import (
    Settings,
    WebAPIConfigModel,
    WebUIAuthConfigModel,
    WebUIConfigModel,
)
from nahida_bot.db.engine import _SCHEMA_MIGRATIONS, DatabaseEngine
from nahida_bot.gateway.app import WebAPIApp
from tests.test_memory_v3_visibility import _ctx

CHAT = "milky:group:100"
DM = "milky:private:alice"


@pytest.fixture
async def env(tmp_path):
    db = DatabaseEngine(tmp_path / "synthetic.db")
    await db.initialize()
    store = SQLiteMemoryStore(db)
    try:
        yield db, store, MemoryService(store, soft_scope=True)
    finally:
        await db.close()


@pytest.mark.parametrize("interrupt", [False, True])
async def test_backfill_reopen(tmp_path, interrupt):
    path = tmp_path / "legacy.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE schema_version(version INTEGER NOT NULL)")
    for sql in _SCHEMA_MIGRATIONS[:33]:
        con.executescript(sql)
    con.execute("INSERT INTO schema_version VALUES (33)")
    con.execute(
        "INSERT INTO memory_items(item_id,scope_type,scope_id,kind,content,sensitivity,metadata_json,created_at,updated_at) VALUES('m','chat',?,'fact','synthetic','secret_like','{}','2026-01-01','2026-01-01')",
        (DM,),
    )
    if interrupt:
        con.execute(
            "CREATE TRIGGER interrupt_once BEFORE UPDATE ON memory_items BEGIN SELECT RAISE(ABORT,'simulated interrupted migration'); END"
        )
    con.commit()
    con.close()
    if interrupt:
        first = DatabaseEngine(path)
        try:
            with pytest.raises(sqlite3.IntegrityError, match="simulated"):
                await first.initialize()
        finally:
            await first.close()
        con = sqlite3.connect(path)
        assert con.execute("SELECT version FROM schema_version").fetchone() == (33,)
        assert "visibility" not in {
            row[1] for row in con.execute("PRAGMA table_info(memory_items)")
        }
        con.execute("DROP TRIGGER interrupt_once")
        con.commit()
        con.close()
    second = DatabaseEngine(path)
    try:
        await second.initialize()
        v = (await second.fetch_one("SELECT version FROM schema_version"))[0]
        row = await second.fetch_one(
            "SELECT sensitivity,visibility,origin_chat_id FROM memory_items WHERE item_id='m'"
        )
        assert v == 34
        assert tuple(row) == ("secret_like", "secret", DM)
    finally:
        await second.close()


@pytest.mark.parametrize("action", ["create", "archive"])
async def test_operator_approval_is_atomic(env, action):
    db, store, service = env
    if action == "archive":
        target = await store.append_item(
            content="older item", scope_type="chat", scope_id=CHAT
        )
        await store.append_candidate(
            candidate_id="c",
            scope_type="chat",
            scope_id=CHAT,
            content="archive older item",
            kind="archive",
            evidence={"item_id": target},
        )
        op = "UPDATE"
    else:
        await store.append_candidate(
            candidate_id="c",
            scope_type="chat",
            scope_id=CHAT,
            content="A synthetic candidate.",
        )
        op = "INSERT"
    async with db.write_transaction():
        await db.execute(
            f"CREATE TRIGGER reject_item BEFORE {op} ON memory_items BEGIN SELECT RAISE(ABORT,'synthetic item failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic"):
        await service.approve_candidate("c")
    await db.close()
    await db.initialize()
    candidate = await store.get_candidate("c")
    count = (
        await db.fetch_one("SELECT COUNT(*) FROM memory_items WHERE status='active'")
    )[0]
    assert count == int(action == "archive")
    assert candidate.status == "pending"
    async with db.write_transaction():
        await db.execute("DROP TRIGGER reject_item")
    results = await asyncio.gather(
        service.approve_candidate("c"),
        service.approve_candidate("c"),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, ValueError) for outcome in results) == 1
    assert sum(isinstance(outcome, dict) for outcome in results) == 1
    assert (await store.get_candidate("c")).status == "accepted"
    assert (
        await db.fetch_one("SELECT COUNT(*) FROM memory_items WHERE status='active'")
    )[0] == int(action == "create")


@pytest.mark.parametrize(
    "visibility,sensitivity",
    [("chat_local", "public"), ("shared", "private"), ("shared", "public")],
)
async def test_web_create_contract(env, visibility, sensitivity):
    db, store, service = env
    app = MagicMock()
    app.settings = Settings(
        db_path=":memory:",
        plugin_paths=[],
        discover_builtin_channels=False,
        webapi=WebAPIConfigModel(auth_token=""),
        webui=WebUIConfigModel(
            enabled=True, auth=WebUIAuthConfigModel(admin_password_hash="")
        ),
    )
    app.memory_store = store
    app.memory_postprocessor = app.workspace_manager = None
    transport = ASGITransport(
        app=WebAPIApp(app).fastapi_app, raise_app_exceptions=False
    )
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/memory/items",
            json=dict(
                title="Test",
                content="A sample note.",
                scope_type="chat",
                scope_id=DM,
                visibility=visibility,
                sensitivity=sensitivity,
            ),
        )
    rows = [
        tuple(x)
        for x in await db.fetch_all(
            "SELECT sensitivity,visibility,origin_chat_id FROM memory_items"
        )
    ]
    if sensitivity == "private" and visibility == "shared":
        assert resp.status_code == 422 and not rows
    else:
        assert resp.status_code == 201 and rows[0][1] == visibility and rows[0][2] == DM


@pytest.mark.parametrize("actor", ["12", "123"])
async def test_exact_relationship_participant(env, actor):
    db, store, service = env
    await store.append_item(
        scope_type="chat",
        scope_id=CHAT,
        visibility="shared",
        about_type="relationship",
        about_id="account:milky:user:123,account:milky:user:456",
        pinned=True,
        content="ONLY_123_AND_456",
    )
    card = await service.load_working_profile(
        ctx=_ctx("milky:user:" + actor, chat=CHAT)
    )
    assert ("ONLY_123_AND_456" in card) == (actor == "123")


async def test_dream_review_does_not_store_diagnostic_as_fact(env):
    db, store, service = env
    await store.ensure_session(CHAT)
    await store.append_turn(
        CHAT, ConversationTurn("user", "long text " * 50, source="user_input")
    )
    await MemoryDreamingService(store, app_name="offline").run_session(
        CHAT, provider=None, max_chars=5
    )
    row = await db.fetch_one("SELECT candidate_id,kind,content FROM memory_candidates")
    assert row[1] == "dream_batch"
    with pytest.raises(ValueError, match="manual review"):
        await service.approve_candidate(row[0])
    assert (await store.get_candidate(row[0])).status == "pending"
    items = [
        tuple(r)
        for r in await db.fetch_all("SELECT kind,content,visibility FROM memory_items")
    ]
    assert not items


async def test_stale_vector_is_replaced(env):
    db, store, service = env
    key = await store.append_item(content="current content")
    provider = HashEmbeddingProvider(dimensions=4)
    await store.upsert_item_embedding(
        key,
        [1.0, 0, 0, 0],
        provider_id=provider.provider_id,
        model=provider.model,
        content_hash="old-content-hash",
    )
    assert not await store.search_items_vector("current", provider)
    updated = await store.embed_items_all_scopes(provider, limit=1)
    assert [
        row.item_id for row in await store.search_items_vector("current", provider)
    ] == [key]
    rows = await db.fetch_all(
        "SELECT content_hash FROM memory_embeddings WHERE item_id=?", (key,)
    )
    assert updated == 1 and any(r[0] != "old-content-hash" for r in rows)


async def test_already_versioned_partial_backfill_preserves_v3_items(tmp_path):
    path = tmp_path / "partial.db"
    db = DatabaseEngine(path)
    await db.initialize()
    try:
        await SQLiteMemoryStore(db).append_item(
            item_id="v3",
            content="existing",
            visibility="chat_local",
            scope_type="chat",
            scope_id=CHAT,
            about_type="account",
            about_id="milky:user:45",
            pinned=True,
        )
        async with db.write_transaction():
            await db.execute("DROP INDEX idx_memory_embedding_repair")
            await db.execute(
                "INSERT INTO memory_items(item_id,scope_type,scope_id,kind,content,sensitivity,metadata_json,created_at,updated_at) "
                "VALUES ('legacy','chat',?,'fact','restricted','secret_like','{}','2026-01-01','2026-01-01')",
                (DM,),
            )
        await db.close()
        await db.initialize()
        assert tuple(
            await db.fetch_one(
                "SELECT visibility, origin_chat_id FROM memory_items WHERE item_id='legacy'"
            )
        ) == ("secret", DM)
        assert tuple(
            await db.fetch_one(
                "SELECT visibility, origin_chat_id, about_id, pinned FROM memory_items WHERE item_id='v3'"
            )
        ) == ("chat_local", CHAT, "milky:user:45", 1)
    finally:
        await db.close()
