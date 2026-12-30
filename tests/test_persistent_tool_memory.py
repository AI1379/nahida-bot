"""Permanent memories, explicit recall, exact names and disposable context summaries."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nahida_bot.agent.compaction import ModelCompactor, memory_safe_history
from nahida_bot.agent.context import ContextBuilder, ContextMessage
from nahida_bot.agent.memory.attribution import (
    EvidenceRef,
    MemoryAttribution,
    MemorySubject,
)
from nahida_bot.agent.memory.dreaming import MemoryDreamingService
from nahida_bot.agent.memory.models import ConversationTurn, MemoryChanges
from nahida_bot.agent.memory.rendering import format_memory_items
from nahida_bot.agent.memory.service import MemoryService
from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.context import SessionContext, current_session
from nahida_bot.core.session_compaction import (
    HistoryCompactionScope,
    SessionHistoryCompactor,
)
from nahida_bot.core.session_runner import SessionRunner
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.plugins.base import InboundMessage
from nahida_bot.plugins.builtin.tools.memory import MemoryTools
from tests.test_model_compaction import Provider, builder


def context(actor="alice", *, chat="100", private=False):
    address = ChatAddress.parse(f"milky:{'private' if private else 'group'}:{chat}")
    return SessionContext(
        platform="milky",
        chat_id=chat,
        session_id=address.chat_key,
        chat_address=address,
        sender_account_key=f"milky:user:{actor}",
        authenticated_account_key=f"milky:user:{actor}",
        inbound_message=InboundMessage(
            message_id=f"msg-{actor}",
            platform="milky",
            chat_id=chat,
            user_id=actor,
            text="请叫我小林。",
            raw_event={},
            is_group=not private,
        ),
    )


@pytest.fixture
async def memory(tmp_path):
    engine = DatabaseEngine(tmp_path / "memory.db")
    await engine.initialize()
    try:
        yield SQLiteMemoryStore(engine), engine
    finally:
        await engine.close()


async def test_revisions_preserve_original_and_links_do_not_expand_visibility(memory):
    store, _ = memory
    service, ctx = MemoryService(store), context()
    old = await service.store_item(
        "coffee",
        "Alice prefers sweet coffee",
        ctx=ctx,
        metadata={"subject": "current_sender"},
    )
    new = await service.update_item_for_context(
        old, "Alice now prefers black coffee", ctx=ctx
    )
    assert new and len(await store.get_items_by_ids([old, new])) == 2
    assert (await store.get_items_by_ids([old]))[
        0
    ].content == "Alice prefers sweet coffee"
    items = await service.get_items_for_context([old], ctx=ctx)
    assert {item.item_id for item in items} == {old, new}
    assert items[0].metadata["visible_links"]["superseded_by"] == [new]
    secret = await store.append_item(
        content="secret in a different chat",
        scope_type="chat",
        scope_id="milky:private:other",
        sensitivity="private",
        metadata={"related_item_ids": [old]},
    )
    assert secret not in {
        item.item_id for item in await service.get_items_for_context([old], ctx=ctx)
    }
    assert await service.archive_item_for_context(old, ctx=ctx) is False
    with pytest.raises(ValueError, match="operator"):
        await service.apply_changes(MemoryChanges(archives=[old]))
    assert await service.archive_item(
        old
    )  # Explicit operator management remains available.
    assert await store.get_items_by_ids([new])


async def test_dream_supersedes_without_archiving(memory):
    store, _ = memory
    ctx = context()
    service = MemoryService(store)
    old = await service.store_item(
        "coffee",
        "Alice prefers sweet coffee",
        ctx=ctx,
        metadata={"subject": "current_sender"},
    )
    await store.ensure_session(ctx.session_id)
    turn = await store.append_turn(
        ctx.session_id,
        ConversationTurn(
            "user",
            "I now prefer black coffee",
            metadata={"message_context": {"sender_id": "alice"}},
        ),
    )
    model = SimpleNamespace(
        chat=AsyncMock(
            return_value=SimpleNamespace(
                content=json.dumps(
                    {
                        "add": [
                            {
                                "title": "coffee",
                                "content": "Alice now prefers black coffee",
                                "subject": {
                                    "kind": "account",
                                    "id": "milky:user:alice",
                                },
                                "evidence_turn_ids": [turn],
                                "supersedes_item_id": old,
                                "confidence": 0.9,
                            }
                        ],
                        "archive": [
                            {
                                "item_id": old,
                                "reason": "outdated",
                                "evidence_turn_ids": [turn],
                            }
                        ],
                    }
                )
            )
        )
    )
    outcome = await MemoryDreamingService(store).run_session(
        ctx.session_id, provider=model
    )
    assert outcome.status == "applied" and outcome.applied == 1
    all_items = await store.search_items("coffee", scope_type=None, scope_id=None)
    assert len(all_items) == 2 and any(item.item_id == old for item in all_items)
    newest = next(item for item in all_items if item.item_id != old)
    assert newest.metadata["replaces_item_id"] == old
    pending = await store.list_candidates(
        scope_type="chat", scope_id=ctx.session_id, status="pending"
    )
    assert pending[0].metadata["rejection_reason"] == "operator_only_archive"
    assert (await store.get_turns_by_ids([turn]))[
        0
    ].turn.content == "I now prefer black coffee"


async def test_recall_confidence_ranks_equal_relevance_without_erasing_low_confidence(
    memory,
):
    store, _ = memory
    ids = []
    for confidence, importance in ((0.2, 0.9), (0.95, 0.1)):
        ids.append(
            await store.append_item(
                title="coffee",
                content="coffee preference",
                scope_type="chat",
                scope_id="milky:group:100",
                confidence=confidence,
                importance=importance,
                metadata={"confidence_basis": "self_report"},
            )
        )
    results = await MemoryService(store).retrieve("coffee", ctx=context(), limit=2)
    assert [item.result_id for item in results] == list(reversed(ids))
    assert len(await store.get_items_by_ids(ids)) == 2
    rendered = format_memory_items([item.raw for item in results])
    assert "Confidence: 0.95" in rendered and "Confidence: 0.20" in rendered


async def test_exact_address_preference_survives_noise_and_revision(memory):
    store, _ = memory
    ctx, service = context(), MemoryService(store)
    old = await service.store_item(
        "称呼",
        "请叫我小林",
        ctx=ctx,
        metadata={
            "source": "memory_tool",
            "subject": "current_sender",
            "preference_key": "address",
            "preferred_name": "小林",
        },
    )
    for index in range(25):
        await service.store_item(
            str(index),
            "unrelated preference",
            ctx=ctx,
            metadata={"subject": "current_sender", "importance": 1},
        )
    result = await service.context_items(
        ctx=ctx, category="person", preference_key="address", limit_per_category=10
    )
    assert [item.item_id for item in result["person"]] == [old]
    new = await service.update_item_for_context(
        old,
        "以后叫我林老师，不要叫小林",
        ctx=ctx,
        metadata={"preferred_name": "林老师", "avoided_names": ["小林"]},
    )
    result = await service.context_items(
        ctx=ctx, category="person", preference_key="address", limit_per_category=10
    )
    assert result["person"][0].item_id == new
    assert {item.item_id for item in result["person"]} == {old, new}
    assert "林老师" in format_memory_items(result["person"])
    assert "superseded_by" in format_memory_items(result["person"])
    assert (
        await service.update_item_for_context(
            new,
            "call Alice Bob",
            ctx=context("bob"),
            metadata={"preferred_name": "Bob"},
        )
        is None
    )


async def test_private_name_and_third_party_claim_do_not_become_public_preferences(
    memory,
):
    store, _ = memory
    service = MemoryService(store, soft_scope=True)
    private = context(chat="alice", private=True)
    item_id = await service.store_item(
        "private name",
        "私聊叫我小林",
        ctx=private,
        metadata={
            "subject": "current_sender",
            "preference_key": "address",
            "preferred_name": "小林",
            "address_scope": "person",
        },
    )
    item = (await store.get_items_by_ids([item_id]))[0]
    assert item.sensitivity == "private"
    group = await service.context_items(
        ctx=context(), category="person", preference_key="address"
    )
    assert group["person"] == []
    bob_report = MemoryAttribution(
        MemorySubject("account", "milky:user:bob"),
        (EvidenceRef.from_context(context("alice")),),
    )
    with pytest.raises(ValueError, match="own user evidence"):
        service.prepare_item(
            "Bob name",
            "Bob prefers X",
            ctx=context(),
            metadata={
                "attribution": bob_report.to_dict(),
                "preference_key": "address",
                "preferred_name": "X",
            },
        )


async def test_tool_only_default_and_exact_address_tool(memory, tmp_path):
    from tests.test_api_bridge import _api

    store, _ = memory
    api, _, _, _ = _api(tmp_path, memory_store=store)
    tools = MemoryTools(api)
    ctx = context()
    token = current_session.set(ctx)
    try:
        await tools.write("请叫我小林", preference_key="address", preferred_name="小林")
        text = await tools.read(
            query="What should I call this person?", preference_key="address"
        )
        assert "Preferred address: 小林" in text
        assert await api.memory_archive("anything") is False
    finally:
        current_session.reset(token)
    assert "memory_archive" not in {tool.name for tool in tools.definitions()}
    assert "memory_get" in {tool.name for tool in tools.definitions()}
    assert (
        await SessionRunner(agent_loop=None, memory_store=store)._load_relevant_memory(
            "小林", session_id=ctx.session_id
        )
        is None
    )
    assert (
        await api.memory_context((ctx.inbound_message,), session_id=ctx.session_id)
        == {}
    )


def test_missing_source_timestamp_does_not_invent_epoch_date():
    assert EvidenceRef.from_context(context()).timestamp == ""


def test_personal_workspace_file_is_not_a_global_prefix(tmp_path):
    (tmp_path / "SOUL.md").write_text("stable persona", encoding="utf8")
    (tmp_path / "USER.md").write_text(
        "other person's private preference", encoding="utf8"
    )
    text = "\n".join(
        message.content
        for message in ContextBuilder().build_prefix(
            system_prompt="system", workspace_root=tmp_path
        )
    )
    assert "stable persona" in text and "private preference" not in text


async def test_compaction_omits_memory_result_body_but_preserves_tool_pair():
    call = ContextMessage(
        role="assistant",
        source="assistant",
        content="",
        metadata={
            "tool_calls": [
                {
                    "id": "call-1",
                    "name": "memory_read",
                    "arguments": {"query": "coffee"},
                }
            ]
        },
    )
    result = ContextMessage(
        role="tool",
        source="tool:memory_read",
        content="OLD SECRET MEMORY " * 30,
        metadata={"tool_name": "memory_read", "tool_call_id": "call-1"},
    )
    replay = memory_safe_history([call, result])
    assert replay[0] == call and replay[1].metadata["tool_call_id"] == "call-1"
    assert "OLD SECRET MEMORY" not in replay[1].content
    provider = Provider()
    await ModelCompactor(builder()).summarize([call, result], provider=provider)
    assert "OLD SECRET MEMORY" not in provider.compactions[0][0][1].content


async def test_correction_invalidates_summary_without_deleting_original_history(memory):
    store, _ = memory
    ctx, service = context(), MemoryService(store)
    await store.ensure_session(ctx.session_id)
    original = await service.store_item("coffee", "sweet coffee", ctx=ctx)
    compactor = SessionHistoryCompactor(store, builder(), Provider())
    scope = HistoryCompactionScope(ctx.session_id, "legacy", "", 20)
    revision = await store.get_memory_revision()
    through = datetime.now(UTC).isoformat()
    assert await compactor._save_checkpoint(
        scope, "previous valid summary", through, revision
    )
    assert (await compactor._load_checkpoint(scope))[0] == "previous valid summary"
    await service.update_item_for_context(original, "black coffee", ctx=ctx)
    assert await compactor._load_checkpoint(scope) == ("", "")
    assert await store.get_items_by_ids([original])
    assert not await compactor._save_checkpoint(
        scope, "stale in-flight summary", through, revision
    )


async def test_memory_revision_migration_preserves_existing_rows(memory):
    store, engine = memory
    assert await store.get_memory_revision() == 0
    key = await store.append_item(content="durable")
    assert (
        await store.get_memory_revision() == 0
    )  # Ordinary additions don't invalidate unrelated summaries.
    await store.archive_item(key)
    assert await store.get_memory_revision() == 1
    assert (
        await engine.fetch_one(
            "SELECT content FROM memory_items WHERE item_id=?", (key,)
        )
    )["content"] == "durable"


async def test_tool_search_uses_semantic_channel_and_embeds_query_once(
    memory, tmp_path
):
    from tests.test_api_bridge import _api
    from nahida_bot.agent.storage.embedding import (
        EmbeddingResult,
        memory_embedding_hash,
    )
    from nahida_bot.core.config import MemoryConfig, MemoryRetrievalConfig

    store, _ = memory
    semantic = await store.append_item(
        title="饮品",
        content="偏好乌龙茶",
        scope_type="chat",
        scope_id="milky:group:100",
    )
    await store.upsert_item_embedding(
        semantic,
        [1.0, 0.0],
        provider_id="test",
        model="test",
        content_hash=memory_embedding_hash("饮品", "偏好乌龙茶"),
    )
    provider = SimpleNamespace(
        embed_texts=AsyncMock(
            return_value=[EmbeddingResult([1.0, 0.0], "test", "test")]
        )
    )
    api, _, _, _ = _api(tmp_path, memory_store=store)
    api._event_bus.context.app.settings.memory = MemoryConfig(
        retrieval=MemoryRetrievalConfig(vector_enabled=True)
    )
    api._event_bus.context.app._memory_embedding_provider = provider
    # An empty global KNN candidate pool must not hide vectors in the allowed scope.
    api._event_bus.context.app._memory_vector_index = SimpleNamespace(
        search=AsyncMock(return_value=[])
    )
    token = current_session.set(context())
    try:
        results = await api.memory_search("tea", limit=3)
    finally:
        current_session.reset(token)
    assert semantic in {result.key for result in results}
    assert provider.embed_texts.await_count == 1


async def test_embedding_failure_keeps_keyword_recall_and_original_memory(memory):
    store, _ = memory
    key = await store.append_item(
        title="coffee",
        content="coffee preference",
        scope_type="chat",
        scope_id="milky:group:100",
    )
    provider = SimpleNamespace(
        embed_texts=AsyncMock(side_effect=RuntimeError("offline"))
    )
    results = await MemoryService(store).retrieve(
        "coffee", ctx=context(), vector_enabled=True, embedding_provider=provider
    )
    assert [result.result_id for result in results] == [key]
    assert provider.embed_texts.await_count == 1


async def test_third_party_amendment_is_a_conflict_not_an_authoritative_replacement(
    memory,
):
    store, _ = memory
    service = MemoryService(store)
    old = await service.store_item(
        "coffee",
        "Alice prefers coffee",
        ctx=context(),
        metadata={"subject": "current_sender"},
    )
    changed = await service.update_item_for_context(
        old, "Bob reports Alice prefers tea", ctx=context("bob")
    )
    assert changed
    new = (await store.get_items_by_ids([changed]))[0]
    assert "replaces_item_id" not in new.metadata
    assert new.metadata["conflicts_with_item_ids"] == [old]
    assert new.metadata["confidence_basis"] == "third_party_report"
    assert new.confidence <= 0.75
    assert {
        ref.account_key for ref in MemoryAttribution.parse(new.metadata).evidence
    } == {"milky:user:bob"}
    assert await store.get_items_by_ids([old])


async def test_schema_31_upgrade_keeps_memories_and_adds_revision_tracking(
    tmp_path, monkeypatch
):
    import nahida_bot.db.engine as engine_module

    migrations = engine_module._SCHEMA_MIGRATIONS
    path = tmp_path / "upgrade.db"
    monkeypatch.setattr(engine_module, "_SCHEMA_MIGRATIONS", migrations[:31])
    before = DatabaseEngine(path)
    await before.initialize()
    # Seed through the actual v31 columns. A current writer also needs
    # the v34 columns, which must not exist until the upgrade commits.
    key = "legacy"
    try:
        async with before.write_transaction():
            await before.execute(
                "INSERT INTO memory_items(item_id, scope_type, scope_id, kind, content, "
                "sensitivity, created_at, updated_at) VALUES "
                "(?, 'global', '__global__', 'fact', ?, 'public', '2026-01-01', '2026-01-01')",
                (key, "Keep this formed memory forever"),
            )
        assert (await before.fetch_one("SELECT version FROM schema_version"))[
            "version"
        ] == 31
        assert "visibility" not in {
            row["name"]
            for row in await before.fetch_all("PRAGMA table_info(memory_items)")
        }
    finally:
        await before.close()
    monkeypatch.setattr(engine_module, "_SCHEMA_MIGRATIONS", migrations)
    after = DatabaseEngine(path)
    await after.initialize()
    try:
        store = SQLiteMemoryStore(after)
        assert (await store.get_items_by_ids([key]))[
            0
        ].content == "Keep this formed memory forever"
        assert await store.get_memory_revision() == 0
        assert (await after.fetch_one("SELECT version FROM schema_version"))[
            "version"
        ] == len(migrations)
    finally:
        await after.close()


async def test_kb_auto_recall_cannot_bypass_tool_only_memory():
    from nahida_bot.agent.retrieval.models import RetrievalResult
    from nahida_bot.core.config import KBAutoRecallConfig

    plugin = SimpleNamespace(
        retrieve_documents=AsyncMock(
            return_value=[
                RetrievalResult(
                    "dream",
                    "memory",
                    "An old promoted memory",
                    "knowledge_base",
                    score=2,
                    metadata={"promoted_from_item_id": "mem-old"},
                ),
                RetrievalResult(
                    "doc",
                    "guide",
                    "External reference material",
                    "knowledge_base",
                    score=1,
                ),
            ]
        )
    )
    manager = SimpleNamespace(
        list_collections=lambda: ["docs"], get=lambda name: object()
    )
    runner = SessionRunner(
        document_store_manager=manager,
        kb_plugin_resolver=lambda: plugin,
        kb_auto_recall_config=KBAutoRecallConfig(enabled=True),
    )
    context_block = await runner._load_relevant_knowledge("reference")
    assert context_block and "External reference material" in context_block.content
    assert "old promoted memory" not in context_block.content


async def test_dreamed_personal_name_follows_confirmed_accounts_without_becoming_public(
    memory, monkeypatch
):
    store, _ = memory
    session = "milky:private:alice"
    await store.ensure_session(session)
    turn_id = await store.append_turn(
        session,
        ConversationTurn(
            "user",
            "以后请叫我小林。",
            metadata={"message_context": {"sender_id": "alice"}},
        ),
    )
    model = SimpleNamespace(
        chat=AsyncMock(
            return_value=SimpleNamespace(
                content=json.dumps(
                    {
                        "add": [
                            {
                                "title": "称呼",
                                "kind": "preference",
                                "content": "本人希望被叫作小林。",
                                "subject": {
                                    "kind": "account",
                                    "id": "milky:user:alice",
                                },
                                "evidence_turn_ids": [turn_id],
                                "preference_key": "address",
                                "preferred_name": "小林",
                                "address_scope": "person",
                            }
                        ],
                        "archive": [],
                    }
                )
            )
        )
    )
    assert (
        await MemoryDreamingService(store).run_session(session, provider=model)
    ).applied == 1
    monkeypatch.setattr(
        store,
        "memory_identity",
        AsyncMock(
            return_value=("alice-person", ["milky:user:alice", "telegram:user:alice"])
        ),
    )
    other = replace(
        context(private=True),
        platform="telegram",
        session_id="telegram:private:alice",
        chat_address=ChatAddress.parse("telegram:private:alice"),
        sender_account_key="telegram:user:alice",
        authenticated_account_key="telegram:user:alice",
        person_id="alice-person",
    )
    service = MemoryService(store, soft_scope=True)
    recalled = (
        await service.context_items(
            ctx=other, category="person", preference_key="address"
        )
    )["person"]
    assert len(recalled) == 1 and recalled[0].metadata["preferred_name"] == "小林"
    assert recalled[0].scope_type == "account" and recalled[0].sensitivity == "private"
    assert (
        await service.context_items(
            ctx=context(), category="person", preference_key="address"
        )
    )["person"] == []
