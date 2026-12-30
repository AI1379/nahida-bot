"""V3 4-value visibility model, schema 034 migration backfill, and successor tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from nahida_bot.agent.memory import HashEmbeddingProvider, SQLiteMemoryStore
from nahida_bot.agent.memory.attribution import EvidenceRef, MemoryAttribution
from nahida_bot.agent.memory.service import MemoryService
from nahida_bot.agent.memory.subjects import MemorySubject
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.context import SessionContext
from nahida_bot.db.engine import DatabaseEngine, _SCHEMA_MIGRATIONS
from nahida_bot.identity.sqlite import SQLiteIdentityStore
from nahida_bot_sdk.messaging import InboundMessage


def _ctx(
    account: str = "milky:user:alice",
    *,
    chat: str = "",
    person: str | None = None,
) -> SessionContext:
    platform, _, user = account.partition(":user:")
    chat_key = chat or f"{platform}:private:{user}"
    addr = ChatAddress.parse(chat_key)
    inbound = InboundMessage(
        message_id=f"m_{user}_{addr.target_id}",
        platform=platform,
        chat_id=addr.target_id,
        user_id=user,
        text="message",
        raw_event={},
        is_group=addr.target_type != "private",
    )
    return SessionContext(
        platform=platform,
        chat_id=addr.target_id,
        session_id=chat_key,
        chat_address=addr,
        sender_account_key=account,
        authenticated_account_key=account,
        person_id=person,
        inbound_message=inbound,
    )


@pytest.fixture
async def stores():
    engine = DatabaseEngine(":memory:")
    await engine.initialize()
    memory = SQLiteMemoryStore(engine)
    identity = SQLiteIdentityStore(engine)
    yield memory, identity, engine
    await engine.close()


async def _link_alice(identity: SQLiteIdentityStore) -> str:
    proposal = await identity.mutations.propose(
        "milky:user:alice", "telegram:user:alice", {"statement": "same person"}
    )
    resolved = await identity.mutations.resolve(
        proposal["candidate_id"], "telegram:user:alice", confirm=True
    )
    return str(resolved["person_id"])


@pytest.mark.asyncio
async def test_four_value_visibility_matrix_across_chats_and_channels(stores) -> None:
    """Verify exact disclosure rules for secret / private_person / chat_local / shared."""
    memory, identity, _ = stores
    person_id = await _link_alice(identity)
    service = MemoryService(memory, soft_scope=True)

    alice_dm_milky = _ctx("milky:user:alice", person=person_id)
    alice_dm_tg = _ctx("telegram:user:alice", person=person_id)
    bob_dm_milky = _ctx("milky:user:bob")
    group_a = _ctx("milky:user:alice", chat="milky:group:roomA", person=person_id)
    group_b = _ctx("milky:user:alice", chat="milky:group:roomB", person=person_id)

    # 1. secret in Milky DM
    secret_id = await service.store_item(
        "diary note",
        "orchid personal promise between us",
        ctx=alice_dm_milky,
        metadata={"subject": "current_sender", "visibility": "secret"},
    )
    # 2. private_person in Milky DM
    priv_id = await service.store_item(
        "private note",
        "orchid private personal preference",
        ctx=alice_dm_milky,
        metadata={"subject": "current_sender", "visibility": "private_person"},
    )
    # 3. chat_local in Group A
    local_id = await service.store_item(
        "group joke",
        "orchid groupA inside joke",
        ctx=group_a,
        metadata={"subject": "chat", "visibility": "chat_local"},
    )
    # 4. shared in Group A
    shared_id = await service.store_item(
        "shared hobby",
        "orchid shared gardening hobby",
        ctx=group_a,
        metadata={"subject": "current_sender", "visibility": "shared"},
    )

    stored = {
        item.item_id: item
        for item in await memory.get_items_by_ids(
            [secret_id, priv_id, local_id, shared_id]
        )
    }
    assert stored[secret_id].visibility == "secret"
    assert stored[priv_id].visibility == "private_person"
    assert stored[local_id].visibility == "chat_local"
    assert stored[shared_id].visibility == "shared"

    # Milky DM: sees secret + private_person + shared (NOT groupA chat_local)
    dm_milky_ids = {
        i.item_id
        for i in await service.search_items_cascade("orchid", ctx=alice_dm_milky)
    }
    assert dm_milky_ids == {secret_id, priv_id, shared_id}

    # Telegram DM (confirmed cross-channel link): sees private_person + shared (NOT secret, NOT groupA chat_local)
    dm_tg_ids = {
        i.item_id for i in await service.search_items_cascade("orchid", ctx=alice_dm_tg)
    }
    assert dm_tg_ids == {priv_id, shared_id}

    # Bob's DM: sees ONLY shared
    dm_bob_ids = {
        i.item_id
        for i in await service.search_items_cascade("orchid", ctx=bob_dm_milky)
    }
    assert dm_bob_ids == {shared_id}

    # Group A: sees chat_local + shared (NEVER private_person, NEVER secret)
    group_a_ids = {
        i.item_id for i in await service.search_items_cascade("orchid", ctx=group_a)
    }
    assert group_a_ids == {local_id, shared_id}

    # Group B: sees ONLY shared (NOT groupA chat_local, NOT private_person, NOT secret)
    group_b_ids = {
        i.item_id for i in await service.search_items_cascade("orchid", ctx=group_b)
    }
    assert group_b_ids == {shared_id}

    # get_items_for_context enforces the exact same contract
    got_group_b = {
        i.item_id
        for i in await service.get_items_for_context(
            [secret_id, priv_id, local_id, shared_id], ctx=group_b
        )
    }
    assert got_group_b == {shared_id}


@pytest.mark.asyncio
async def test_third_party_private_note_in_alice_dm_never_leaks_to_bob_dm(
    stores,
) -> None:
    """Private note written in Alice's DM about Bob must NOT surface in Bob's DM."""
    memory, _, _ = stores
    service = MemoryService(memory, soft_scope=True)
    alice_dm = _ctx("milky:user:alice")
    bob_dm = _ctx("milky:user:bob")

    item_id = await memory.append_item(
        title="bob fear",
        content="Alice privately reported that Bob is afraid of heights (mango).",
        scope_type="chat",
        scope_id=alice_dm.session_id,
        sensitivity="private",
        visibility="private_person",
        about_type="account",
        about_id="milky:user:bob",
        origin_chat_id=alice_dm.session_id,
        trust_tier="reported",
        metadata={
            "attribution": MemoryAttribution(
                MemorySubject("account", "milky:user:bob"),
                (EvidenceRef.from_context(alice_dm),),
            ).to_dict(),
            "confidence_basis": "third_party_report",
        },
    )
    stored = (await memory.get_items_by_ids([item_id]))[0]
    assert stored.visibility == "private_person"
    assert stored.trust_tier == "reported"
    assert stored.origin_chat_id == alice_dm.session_id

    # Alice can still read her own private note in her DM.
    assert [
        i.item_id for i in await service.search_items_cascade("mango", ctx=alice_dm)
    ] == [item_id]
    # Bob MUST NOT see Alice's private gossip about him in his own DM!
    assert await service.search_items_cascade("mango", ctx=bob_dm) == []


@pytest.mark.asyncio
async def test_visibility_filtered_before_limit_prevents_starvation(stores) -> None:
    """High-importance restricted items in another chat must not starve visible hits."""
    memory, _, _ = stores
    service = MemoryService(memory, soft_scope=True)
    for i in range(15):
        await memory.append_item(
            title=f"secret {i}",
            content=f"starfruit secret detail {i}",
            scope_type="chat",
            scope_id="milky:private:other",
            importance=1.0,
            visibility="secret",
            origin_chat_id="milky:private:other",
        )
    visible_id = await memory.append_item(
        title="shared low importance",
        content="starfruit shared detail",
        scope_type="chat",
        scope_id="milky:group:roomA",
        importance=0.1,
        visibility="shared",
        origin_chat_id="milky:group:roomA",
        about_type="chat",
        about_id="milky:group:roomA",
    )

    hits = await service.search_items_cascade(
        "starfruit", ctx=_ctx("milky:user:alice", chat="milky:group:roomB"), limit=1
    )
    assert [h.item_id for h in hits] == [visible_id]


@pytest.mark.asyncio
async def test_one_hop_visible_successor_surfaces_renamed_version(stores) -> None:
    """A newer replacement surfaces even when its new wording omits the old query term."""
    memory, _, _ = stores
    service = MemoryService(memory, soft_scope=True)
    group_a = _ctx("milky:user:alice", chat="milky:group:roomA")
    alice_dm = _ctx("milky:user:alice")

    old_id = await service.store_item(
        "city",
        "Alice lives in Kyoto.",
        ctx=group_a,
        metadata={"subject": "current_sender", "visibility": "shared"},
    )
    new_id = await service.update_item_for_context(
        old_id,
        "Alice relocated to Sapporo.",
        ctx=group_a,
        metadata={"visibility": "shared"},
    )
    assert new_id is not None

    # Querying the old city ("Kyoto") pulls in the newer visible replacement ("Sapporo") at #1.
    results = await service.retrieve("Kyoto", ctx=group_a, limit=5)
    assert results
    assert results[0].result_id == new_id
    assert any(
        r.result_id == old_id
        and r.raw is not None
        and r.raw.metadata.get("visible_links", {}).get("superseded_by") == [new_id]
        for r in results
    )

    # A private replacement must NEVER surface via successor hop into a group!
    priv_old = await service.store_item(
        "hobby",
        "Alice collects porcelain teacups.",
        ctx=alice_dm,
        metadata={"subject": "current_sender", "visibility": "shared"},
    )
    priv_new = await service.update_item_for_context(
        priv_old,
        "Alice stopped collecting porcelain and switched to vintage watches.",
        ctx=alice_dm,
        metadata={"visibility": "private_person"},
    )
    assert priv_new is not None
    group_results = await service.retrieve("porcelain", ctx=group_a, limit=5)
    assert [r.result_id for r in group_results] == [priv_old]


@pytest.mark.asyncio
async def test_vector_search_for_viewer_enforces_visibility(stores) -> None:
    """Vector retrieval shares the exact same 4-value visibility boundary."""
    memory, _, _ = stores
    provider = HashEmbeddingProvider(dimensions=32)
    service = MemoryService(memory, soft_scope=True)
    alice_dm = _ctx("milky:user:alice")
    group_a = _ctx("milky:user:alice", chat="milky:group:roomA")

    priv_id = await service.store_item(
        "private vector",
        "lavender bedtime tea routine",
        ctx=alice_dm,
        metadata={"subject": "current_sender", "visibility": "private_person"},
    )
    shared_id = await service.store_item(
        "shared vector",
        "lavender garden tips",
        ctx=group_a,
        metadata={"subject": "chat", "visibility": "shared"},
    )
    await memory.embed_items_all_scopes(provider, limit=100)

    group_hits = await service.retrieve(
        "lavender",
        ctx=group_a,
        limit=5,
        embedding_provider=provider,
        fts_enabled=False,
        vector_enabled=True,
        hybrid_enabled=False,
    )
    assert [r.result_id for r in group_hits] == [shared_id]

    dm_hits = await service.retrieve(
        "lavender",
        ctx=alice_dm,
        limit=5,
        embedding_provider=provider,
        fts_enabled=False,
        vector_enabled=True,
        hybrid_enabled=False,
    )
    assert {r.result_id for r in dm_hits} == {priv_id, shared_id}


@pytest.mark.asyncio
async def test_schema_033_to_034_migration_backfills_v3_columns_deterministically(
    tmp_path: Path,
) -> None:
    """Upgrading a real schema-33 DB backfills visibility, subject, origin, and trust."""
    db_path = tmp_path / "legacy_v33.db"
    # Build a schema-33 database using migrations 1..33 only, without V3 columns.
    raw = sqlite3.connect(db_path)
    raw.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    for sql in _SCHEMA_MIGRATIONS[:33]:
        raw.executescript(sql)
    raw.execute("INSERT INTO schema_version (version) VALUES (33)")
    # Add pre-034 ensured columns so legacy rows match production schema 33.
    for col, decl in [
        ("parent_id", "TEXT NOT NULL DEFAULT ''"),
        ("root_id", "TEXT NOT NULL DEFAULT ''"),
        ("node_type", "TEXT NOT NULL DEFAULT 'leaf'"),
        ("path", "TEXT NOT NULL DEFAULT ''"),
        ("source_id", "TEXT NOT NULL DEFAULT ''"),
        ("sensitivity_source", "TEXT NOT NULL DEFAULT 'default'"),
    ]:
        raw.execute(f"ALTER TABLE memory_items ADD COLUMN {col} {decl}")

    now = "2026-12-28T00:00:00+00:00"
    legacy_rows: list[tuple[Any, ...]] = [
        # 1. legacy person-scoped secret_like with single-origin evidence
        (
            "m_secret",
            "person",
            "p_alice",
            "fact",
            "secret",
            "secret note",
            "active",
            0.9,
            0.5,
            "secret_like",
            "explicit",
            "memory_tool",
            "{}",
            json.dumps(
                {
                    "attribution": MemoryAttribution(
                        MemorySubject("account", "milky:user:alice"),
                        (
                            EvidenceRef(
                                1,
                                "milky:private:alice",
                                "milky:private:alice",
                                "milky:user:alice",
                                "Alice",
                                "msg1",
                                "",
                                now,
                                "user",
                                "user_input",
                            ),
                        ),
                    ).to_dict(),
                    "confidence_basis": "self_report",
                }
            ),
            now,
            now,
        ),
        # 2. legacy private account preference
        (
            "m_priv",
            "account",
            "milky:user:alice",
            "preference",
            "addr",
            "call me Alice",
            "active",
            0.9,
            0.5,
            "private",
            "default",
            "consolidation",
            "{}",
            json.dumps(
                {
                    "attribution": MemoryAttribution(
                        MemorySubject("account", "milky:user:alice")
                    ).to_dict(),
                    "confidence_basis": "self_report",
                    "preference_key": "address",
                    "address_scope": "person",
                }
            ),
            now,
            now,
        ),
        # 3. legacy group alias (portable=false)
        (
            "m_local",
            "chat",
            "milky:group:100",
            "fact",
            "alias",
            "Old Wang in this group",
            "active",
            0.8,
            0.5,
            "public",
            "default",
            "consolidation",
            "{}",
            json.dumps(
                {
                    "portable": False,
                    "relation": "alias",
                    "subject_account_key": "milky:user:wang",
                }
            ),
            now,
            now,
        ),
        # 4. legacy webui shared public fact
        (
            "m_shared",
            "global",
            "__global__",
            "decision",
            "rule",
            "Use Chinese by default",
            "active",
            1.0,
            0.8,
            "public",
            "default",
            "webui",
            "{}",
            json.dumps(
                {
                    "attribution": MemoryAttribution(
                        MemorySubject("bot", "self")
                    ).to_dict(),
                }
            ),
            now,
            now,
        ),
    ]
    raw.executemany(
        "INSERT INTO memory_items "
        "(item_id, scope_type, scope_id, kind, title, content, status, confidence, "
        "importance, sensitivity, sensitivity_source, source, evidence_json, metadata_json, "
        "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        legacy_rows,
    )
    raw.commit()
    raw.close()

    # Run DatabaseEngine.initialize() to migrate 33 -> 34.
    engine = DatabaseEngine(db_path)
    await engine.initialize()
    try:
        ver_row = await engine.fetch_one("SELECT version FROM schema_version")
        assert ver_row is not None and int(ver_row["version"]) == len(
            _SCHEMA_MIGRATIONS
        )

        store = SQLiteMemoryStore(engine)
        items = {
            item.item_id: item
            for item in await store.get_items_by_ids(
                ["m_secret", "m_priv", "m_local", "m_shared"]
            )
        }
        assert items["m_secret"].visibility == "secret"
        assert items["m_secret"].origin_chat_id == "milky:private:alice"
        assert items["m_secret"].about_type == "account"
        assert items["m_secret"].about_id == "milky:user:alice"
        assert items["m_secret"].trust_tier == "direct"

        assert items["m_priv"].visibility == "private_person"
        assert items["m_priv"].about_type == "account"
        assert items["m_priv"].about_id == "milky:user:alice"
        assert items["m_priv"].trust_tier == "direct"

        assert items["m_local"].visibility == "chat_local"
        assert items["m_local"].origin_chat_id == "milky:group:100"
        assert items["m_local"].about_type == "account"
        assert items["m_local"].about_id == "milky:user:wang"

        assert items["m_shared"].visibility == "shared"
        assert items["m_shared"].about_type == "bot"
        assert items["m_shared"].about_id == "self"
        assert items["m_shared"].trust_tier == "operator"
        assert items["m_shared"].pinned is False

        # Updating pinned must bump memory_revision via the updated trigger.
        rev_before = await store.get_memory_revision()
        assert await store.set_item_pinned("m_shared", True)
        rev_after = await store.get_memory_revision()
        assert rev_after > rev_before
    finally:
        await engine.close()
