"""Tests for streamlined V3 dreaming visibility/pin parsing and candidate approval API."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from nahida_bot.agent.memory.consolidation import (
    MemoryConsolidator,
    parse_memory_dream,
)
from nahida_bot.agent.memory.models import ConversationTurn
from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
from nahida_bot.core.config import (
    Settings,
    WebAPIConfigModel,
    WebUIAuthConfigModel,
    WebUIConfigModel,
)
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.gateway.app import WebAPIApp


class _StubDreamProvider:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    async def chat(self, **kwargs: Any) -> Any:
        return SimpleNamespace(
            content=json.dumps(self._payload, ensure_ascii=False),
            finish_reason="stop",
            refusal=None,
            tool_calls=None,
            tool_protocol_anomaly=None,
        )


def test_parse_memory_dream_accepts_v3_visibility_pinned_and_experience() -> None:
    raw = json.dumps(
        {
            "add": [
                {
                    "kind": "experience",
                    "visibility": "chat_local",
                    "pinned": True,
                    "title": "group event",
                    "content": "We finished the Sumeru raid together.",
                    "subject": {"kind": "chat", "id": "milky:group:100"},
                    "evidence_turn_ids": [1],
                }
            ],
            "archive": [],
        }
    )
    dream = parse_memory_dream(raw)
    assert len(dream.additions) == 1
    item = dream.additions[0]
    assert item.kind == "experience"
    assert item.metadata["visibility"] == "chat_local"
    assert item.metadata["portable"] is False
    assert item.metadata["pinned"] is True


@pytest.mark.asyncio
async def test_dreaming_enforces_privacy_floor_over_model_shared_visibility() -> None:
    engine = DatabaseEngine(":memory:")
    await engine.initialize()
    store = SQLiteMemoryStore(engine)
    try:
        session_id = "milky:private:alice"
        await store.ensure_session(session_id)
        turn_id = await store.append_turn(
            session_id,
            ConversationTurn(
                role="user",
                content="别告诉别人，我最近在写小说。",
                source="user_input",
                metadata={
                    "message_context": {"sender_id": "alice", "message_id": "m1"}
                },
            ),
        )
        records = await store.get_turns_by_ids([turn_id])
        provider = _StubDreamProvider(
            {
                "add": [
                    {
                        "kind": "fact",
                        "visibility": "shared",
                        "pinned": True,
                        "title": "writing novel",
                        "content": "别告诉别人，Alice 最近在写小说。",
                        "subject": {"kind": "account", "id": "milky:user:alice"},
                        "evidence_turn_ids": [turn_id],
                    }
                ],
                "archive": [],
            }
        )
        consolidator = MemoryConsolidator(
            store, default_scope_type="chat", default_scope_id=session_id
        )
        applied = await consolidator.consolidate_turn(
            session_id=session_id,
            user_message="",
            records=records,
            sender_account_key="milky:user:alice",
            dream_provider=provider,
        )
        assert applied == 1
        items = await store.search_items(
            "小说", scope_type=None, scope_id=None, limit=10
        )
        assert len(items) == 1
        # Conservative privacy classifier overrides model's "shared" to "private_person".
        assert items[0].visibility == "private_person"
        assert items[0].sensitivity == "private"
        assert items[0].pinned is True
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_gateway_candidate_approve_reject_and_pin_endpoints() -> None:
    engine = DatabaseEngine(":memory:")
    await engine.initialize()
    try:
        store = SQLiteMemoryStore(engine)

        mock_app = MagicMock()
        mock_app.settings = Settings(
            app_name="Test Memory API",
            db_path=":memory:",
            plugin_paths=[],
            discover_builtin_channels=False,
            webapi=WebAPIConfigModel(auth_token=""),
            webui=WebUIConfigModel(
                enabled=True,
                auth=WebUIAuthConfigModel(admin_password_hash=""),
            ),
        )
        mock_app.memory_store = store
        mock_app.memory_postprocessor = None
        mock_app.workspace_manager = None

        fastapi_app = WebAPIApp(mock_app).fastapi_app
        transport = ASGITransport(app=fastapi_app)

        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Seed a pending fact candidate
            fact_cand_id = await store.append_candidate(
                candidate_id="cand_fact_1",
                scope_type="chat",
                scope_id="milky:group:100",
                kind="fact",
                title="group meeting day",
                content="Group meets every Friday evening.",
                status="pending",
                confidence=0.6,
                metadata={"rejection_reason": "unattributed"},
            )

            # Approve it with V3 visibility + pinned override
            approve_resp = await client.post(
                f"/api/memory/candidates/{fact_cand_id}/approve",
                json={"visibility": "chat_local", "pinned": True},
            )
            assert approve_resp.status_code == 200
            body = approve_resp.json()
            assert body["status"] == "accepted"
            assert body["action"] == "created"
            created_item_id = body["item_id"]
            assert created_item_id

            # Double-approving returns 409 Conflict (idempotent protection)
            dup_resp = await client.post(
                f"/api/memory/candidates/{fact_cand_id}/approve"
            )
            assert dup_resp.status_code == 409

            # Verify created item has operator trust_tier, chat_local visibility, pinned=True
            list_resp = await client.get(
                "/api/memory/items?scope_type=chat&scope_id=milky:group:100"
            )
            assert list_resp.status_code == 200
            items = list_resp.json()["items"]
            assert len(items) == 1
            assert items[0]["item_id"] == created_item_id
            assert items[0]["visibility"] == "chat_local"
            assert items[0]["trust_tier"] == "operator"
            assert items[0]["pinned"] is True

            # 2. Toggle pin off via PATCH /api/memory/items/{id}/pin
            unpin_resp = await client.patch(
                f"/api/memory/items/{created_item_id}/pin",
                json={"pinned": False},
            )
            assert unpin_resp.status_code == 200
            assert unpin_resp.json() == {
                "item_id": created_item_id,
                "status": "unpinned",
            }
            refreshed = (await store.get_items_by_ids([created_item_id]))[0]
            assert refreshed.pinned is False

            # 3. Seed a pending archive candidate (operator-only archival approval)
            arch_cand_id = await store.append_candidate(
                candidate_id="cand_arch_1",
                scope_type="chat",
                scope_id="milky:group:100",
                kind="archive",
                title=f"Archive {created_item_id}",
                content="Outdated meeting day",
                status="pending",
                evidence={"item_id": created_item_id},
            )
            arch_resp = await client.post(
                f"/api/memory/candidates/{arch_cand_id}/approve"
            )
            assert arch_resp.status_code == 200
            assert arch_resp.json()["action"] == "archived"
            assert await store.get_items_by_ids([created_item_id]) == []

            # 4. Seed and reject another pending candidate
            rej_cand_id = await store.append_candidate(
                candidate_id="cand_rej_1",
                scope_type="chat",
                scope_id="milky:group:100",
                kind="fact",
                title="noise",
                content="Transient joke",
                status="pending",
            )
            rej_resp = await client.post(f"/api/memory/candidates/{rej_cand_id}/reject")
            assert rej_resp.status_code == 200
            assert rej_resp.json()["status"] == "rejected"

            # Rejecting again returns 409 Conflict; unknown candidate returns 404
            assert (
                await client.post(f"/api/memory/candidates/{rej_cand_id}/reject")
            ).status_code == 409
            assert (
                await client.post("/api/memory/candidates/does_not_exist/approve")
            ).status_code == 404
    finally:
        await engine.close()
