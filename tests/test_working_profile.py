"""Tests for V3 Working Profile (常驻名片) and KV-cache-friendly tail injection."""

from __future__ import annotations

from typing import Any

import pytest

from nahida_bot.agent.compaction import memory_safe_history
from nahida_bot.agent.context import ContextMessage
from nahida_bot.agent.memory import SQLiteMemoryStore
from nahida_bot.agent.memory.models import ConversationTurn
from nahida_bot.agent.memory.service import MemoryService
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.config import MemoryRetrievalConfig, WorkingProfileConfig
from nahida_bot.core.context import SessionContext, current_session
from nahida_bot.core.session_runner import (
    SessionRunner,
    _SessionRunRequest,
    _SessionRunRuntime,
)
from nahida_bot.db.engine import DatabaseEngine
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
        text="hello",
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


@pytest.mark.asyncio
async def test_working_profile_surfaces_address_and_pinned_respecting_visibility(
    stores,
) -> None:
    """Working Profile deterministically loads visible address prefs & pinned cards only."""
    memory, identity, _ = stores
    proposal = await identity.mutations.propose(
        "milky:user:alice", "telegram:user:alice", {}
    )
    resolved = await identity.mutations.resolve(
        proposal["candidate_id"], "telegram:user:alice", confirm=True
    )
    person_id = str(resolved["person_id"])

    service = MemoryService(memory, soft_scope=True)
    alice_dm = _ctx("milky:user:alice", person=person_id)
    alice_tg_dm = _ctx("telegram:user:alice", person=person_id)
    group_a = _ctx("milky:user:alice", chat="milky:group:roomA", person=person_id)
    group_b = _ctx("milky:user:alice", chat="milky:group:roomB", person=person_id)

    # 1. Private person address preference ("小艾") + private pinned card
    await service.store_item(
        "private address",
        "私聊请叫我小艾",
        ctx=alice_dm,
        metadata={
            "subject": "current_sender",
            "preference_key": "address",
            "preferred_name": "小艾",
            "avoided_names": ["艾老师"],
            "address_scope": "person",
        },
    )
    await service.store_item(
        "private bio",
        "Alice is preparing a surprise birthday party.",
        ctx=alice_dm,
        metadata={
            "subject": "current_sender",
            "visibility": "private_person",
            "pinned": True,
        },
    )
    # 2. Group A chat-local alias ("阿A") + Group A pinned card
    await service.store_item(
        "groupA alias",
        "在A群叫我阿A",
        ctx=group_a,
        metadata={
            "subject": "current_sender",
            "preference_key": "address",
            "preferred_name": "阿A",
            "address_scope": "chat",
        },
    )
    await service.store_item(
        "groupA role",
        "Room A is the weekly Genshin lore reading group.",
        ctx=group_a,
        metadata={
            "subject": "chat",
            "visibility": "chat_local",
            "pinned": True,
        },
    )
    # 3. Shared pinned card about Alice (visible in Group A, Group B, and DMs)
    await service.store_item(
        "alice role",
        "Alice maintains the wiki parser.",
        ctx=group_a,
        metadata={
            "subject": "current_sender",
            "visibility": "shared",
            "pinned": True,
        },
    )
    # 4. Non-pinned ordinary memory (must NOT enter Working Profile)
    await service.store_item(
        "unpinned detail",
        "Alice ate ramen last Tuesday.",
        ctx=group_a,
        metadata={
            "subject": "current_sender",
            "visibility": "shared",
            "pinned": False,
        },
    )

    # Milky DM: sees private address ("小艾"), private pinned bio, shared pinned card;
    # NEVER sees Group A's chat_local alias/card or unpinned ramen detail.
    dm_profile = await service.load_working_profile(ctx=alice_dm)
    assert "小艾" in dm_profile
    assert "艾老师" in dm_profile
    assert "surprise birthday party" in dm_profile
    assert "wiki parser" in dm_profile
    assert "阿A" not in dm_profile
    assert "lore reading group" not in dm_profile
    assert "ramen" not in dm_profile

    # Telegram DM (confirmed linked): also gets private address ("小艾") + private bio!
    tg_profile = await service.load_working_profile(ctx=alice_tg_dm)
    assert "小艾" in tg_profile
    assert "surprise birthday party" in tg_profile
    assert "阿A" not in tg_profile

    # Group A: sees chat-local alias ("阿A"), Group A card, shared card;
    # NEVER leaks private_person address ("小艾") or private bio!
    ga_profile = await service.load_working_profile(ctx=group_a)
    assert "阿A" in ga_profile
    assert "lore reading group" in ga_profile
    assert "wiki parser" in ga_profile
    assert "小艾" not in ga_profile
    assert "surprise birthday party" not in ga_profile

    # Group B: sees ONLY shared pinned card; NEVER leaks Group A chat_local or private_person!
    gb_profile = await service.load_working_profile(ctx=group_b)
    assert "wiki parser" in gb_profile
    assert "阿A" not in gb_profile
    assert "lore reading group" not in gb_profile
    assert "小艾" not in gb_profile
    assert "surprise birthday party" not in gb_profile


@pytest.mark.asyncio
async def test_working_profile_respects_max_chars_and_skips_superseded_versions(
    stores,
) -> None:
    """Hard char budget holds strictly and superseded cards are replaced by newer ones."""
    memory, _, _ = stores
    service = MemoryService(memory, soft_scope=True)
    group_a = _ctx("milky:user:alice", chat="milky:group:roomA")

    old_addr = await service.store_item(
        "addr v1",
        "叫我旧名",
        ctx=group_a,
        metadata={
            "subject": "current_sender",
            "preference_key": "address",
            "preferred_name": "旧名",
            "address_scope": "chat",
        },
    )
    await service.update_item_for_context(
        old_addr,
        "改叫新名",
        ctx=group_a,
        metadata={
            "preference_key": "address",
            "preferred_name": "新名",
            "address_scope": "chat",
        },
    )
    await service.store_item(
        "long pinned",
        "A" * 500,
        ctx=group_a,
        metadata={"subject": "chat", "visibility": "chat_local", "pinned": True},
    )

    profile = await service.load_working_profile(ctx=group_a, max_chars=260)
    assert len(profile) <= 260
    assert "新名" in profile
    assert "旧名" not in profile


@pytest.mark.asyncio
async def test_session_runner_injects_working_profile_at_dynamic_tail_preserving_prefix(
    stores,
) -> None:
    """Working Profile is appended AFTER dialogue history as user-role ephemeral data."""
    memory, _, _ = stores
    group_a = _ctx("milky:user:alice", chat="milky:group:roomA")
    service = MemoryService(memory, soft_scope=True)
    await service.store_item(
        "alice group alias",
        "在这个群里叫我阿A",
        ctx=group_a,
        metadata={
            "subject": "current_sender",
            "preference_key": "address",
            "preferred_name": "阿A",
            "address_scope": "chat",
        },
    )

    runner = SessionRunner(
        memory_store=memory,
        memory_retrieval_config=MemoryRetrievalConfig(
            automatic_recall_enabled=False, soft_scope=True
        ),
        memory_working_profile_config=WorkingProfileConfig(enabled=True, max_chars=600),
    )

    req = _SessionRunRequest(
        user_message="今天讨论什么？",
        session_id=group_a.session_id,
        system_prompt="You are Nahida.",
        workspace_id="default",
        workspace_root=None,
        attachments=(),
        message_context=None,
        provider_id=None,
        model=None,
        reasoning_effort=None,
        tool_allowlist=None,
        tool_filter=None,
        source_tag="user_input",
        agent_instruction="",
        trigger_kind="user",
        ephemeral_context="",
        attention_episode_id="",
        stop_event=None,
    )
    runtime: Any = _SessionRunRuntime(
        request=req,
        history=[
            ContextMessage(role="user", source="history", content="earlier question"),
            ContextMessage(
                role="assistant", source="history", content="earlier answer"
            ),
        ],
    )

    token = current_session.set(group_a)
    try:
        await runner._append_dynamic_context(runtime)
    finally:
        current_session.reset(token)

    # Prefix history messages are untouched; Working Profile sits at the tail as role="user".
    assert len(runtime.history) == 3
    assert runtime.history[0].content == "earlier question"
    assert runtime.history[1].content == "earlier answer"
    tail = runtime.history[2]
    assert tail.role == "user"
    assert tail.source == "working_profile"
    assert (tail.metadata or {}).get("ephemeral") is True
    assert "阿A" in tail.content

    # Compaction safety: memory_safe_history strips ephemeral working_profile cards.
    compacted_input = memory_safe_history(runtime.history)
    assert all(msg.source != "working_profile" for msg in compacted_input)


@pytest.mark.asyncio
async def test_working_profile_returns_empty_when_nothing_pinned_or_addressed(
    stores,
) -> None:
    """Turns with no address preferences or pinned items inject nothing (zero overhead)."""
    memory, _, _ = stores
    group_a = _ctx("milky:user:alice", chat="milky:group:roomA")
    await memory.ensure_session(group_a.session_id)
    await memory.append_turn(
        group_a.session_id,
        ConversationTurn(role="user", content="hello", source="user_input"),
    )
    service = MemoryService(memory, soft_scope=True)
    assert await service.load_working_profile(ctx=group_a) == ""
