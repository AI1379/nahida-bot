"""SQLite-backed memory store implementation."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from nahida_bot.agent.memory.models import (
    GROUP_DIALOGUE_SOURCES,
    ConversationTurn,
    MemoryCandidate,
    MemoryChanges,
    MemoryEmbedding,
    MemoryItem,
    MemoryRecord,
    SessionSummary,
    normalize_sensitivity,
    normalize_sensitivity_source,
)
from nahida_bot.agent.memory.portability import normalize_portable
from nahida_bot.agent.memory.scope import SCOPE_ID_GLOBAL, SCOPE_TYPE_GLOBAL
from nahida_bot.agent.memory.store import MemoryStore
from nahida_bot.agent.memory.visibility import (
    MemoryViewer,
    derive_about,
    derive_origin_chat_id,
    derive_trust_tier,
    derive_visibility,
    item_visible_to_viewer,
    normalize_about_type,
    normalize_trust_tier,
    normalize_visibility,
)
from nahida_bot.agent.storage.embedding import (
    EmbeddingProvider,
    memory_embedding_text,
    memory_text_hash,
    stable_embedding_id,
)
from nahida_bot.agent.storage.tokenization import (
    build_fts_query,
    extract_keywords,
    tokenize_for_fts,
)
from nahida_bot.agent.storage.vector import (
    VectorIndex,
    VectorRecord,
    fuse_hybrid_rankings,
    hybrid_candidate_limit,
    rank_by_cosine,
)
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.sqlite_memory_repo import SQLiteMemoryRepository


def _row_to_record(
    row: dict[str, Any], *, keywords: list[str] | None = None
) -> MemoryRecord:
    """Convert a repository row dict into a MemoryRecord."""
    created_at_raw = row.get("created_at", "")
    if isinstance(created_at_raw, str) and created_at_raw:
        created_at = datetime.fromisoformat(created_at_raw)
    else:
        created_at = datetime.now(UTC)

    metadata = row.get("metadata")
    if not isinstance(metadata, dict):
        metadata = None

    return MemoryRecord(
        turn_id=row.get("id", 0),
        session_id=row.get("session_id", ""),
        turn=ConversationTurn(
            role=row.get("role", ""),
            content=row.get("content", ""),
            source=row.get("source", ""),
            metadata=metadata,
            created_at=created_at,
        ),
        keywords=list(keywords) if keywords else [],
    )


def _row_to_item(row: dict[str, Any]) -> MemoryItem:
    """Convert a repository row dict into a MemoryItem."""
    created_at_raw = row.get("created_at", "")
    updated_at_raw = row.get("updated_at", "")
    created_at = (
        datetime.fromisoformat(created_at_raw)
        if isinstance(created_at_raw, str) and created_at_raw
        else datetime.now(UTC)
    )
    updated_at = (
        datetime.fromisoformat(updated_at_raw)
        if isinstance(updated_at_raw, str) and updated_at_raw
        else created_at
    )
    evidence = row.get("evidence")
    metadata = row.get("metadata")
    meta_dict = metadata if isinstance(metadata, dict) else {}
    scope_type = str(row.get("scope_type", ""))
    scope_id = str(row.get("scope_id", ""))
    sensitivity = normalize_sensitivity(row.get("sensitivity", "public"))
    source = str(row.get("source", "plugin"))
    origin_chat_id = str(row.get("origin_chat_id", "") or "")
    if not origin_chat_id and "origin_chat_id" not in row:
        origin_chat_id = derive_origin_chat_id(
            scope_type=scope_type, scope_id=scope_id, metadata=meta_dict
        )
    if "visibility" in row and row.get("visibility"):
        visibility = normalize_visibility(row.get("visibility"))
    else:
        visibility = derive_visibility(
            scope_type=scope_type,
            scope_id=scope_id,
            sensitivity=sensitivity,
            portable=normalize_portable(meta_dict.get("portable"), default=True),
            origin_chat_id=origin_chat_id,
            relation=str(meta_dict.get("relation", "") or ""),
            address_scope=str(meta_dict.get("address_scope", "") or ""),
        )
    if "about_type" in row and row.get("about_type"):
        about_type = normalize_about_type(row.get("about_type"))
        about_id = str(row.get("about_id", "") or "")
    else:
        about_type, about_id = derive_about(metadata=meta_dict)
    if "trust_tier" in row and row.get("trust_tier"):
        trust_tier = normalize_trust_tier(row.get("trust_tier"))
    else:
        trust_tier = derive_trust_tier(
            source=source,
            confidence_basis=str(meta_dict.get("confidence_basis", "") or ""),
        )
    return MemoryItem(
        item_id=str(row.get("item_id", "")),
        scope_type=scope_type,
        scope_id=scope_id,
        kind=str(row.get("kind", "")),
        title=str(row.get("title", "")),
        content=str(row.get("content", "")),
        status=str(row.get("status", "active")),
        confidence=float(row.get("confidence", 1.0)),
        importance=float(row.get("importance", 0.5)),
        sensitivity=sensitivity,
        sensitivity_source=normalize_sensitivity_source(
            row.get("sensitivity_source", "default")
        ),
        source=source,
        evidence=evidence if isinstance(evidence, dict) else {},
        metadata=meta_dict,
        created_at=created_at,
        updated_at=updated_at,
        score=float(row.get("score", 0.0)),
        parent_id=str(row.get("parent_id", "") or ""),
        root_id=str(row.get("root_id", "") or ""),
        node_type=str(row.get("node_type", "leaf") or "leaf"),
        path=str(row.get("path", "") or ""),
        source_id=str(row.get("source_id", "") or ""),
        visibility=visibility,
        about_type=about_type,
        about_id=about_id,
        origin_chat_id=origin_chat_id,
        trust_tier=trust_tier,
        pinned=bool(row.get("pinned", False)),
    )


def _row_to_embedding(row: dict[str, Any]) -> MemoryEmbedding:
    """Convert a repository row dict into a MemoryEmbedding."""
    created_at_raw = row.get("created_at", "")
    created_at = (
        datetime.fromisoformat(created_at_raw)
        if isinstance(created_at_raw, str) and created_at_raw
        else datetime.now(UTC)
    )
    raw_embedding = row.get("embedding")
    embedding = raw_embedding if isinstance(raw_embedding, list) else []
    return MemoryEmbedding(
        embedding_id=str(row.get("embedding_id", "")),
        item_id=str(row.get("item_id", "")),
        provider_id=str(row.get("provider_id", "")),
        model=str(row.get("model", "")),
        dimensions=int(row.get("dimensions", 0)),
        content_hash=str(row.get("content_hash", "")),
        embedding=[float(value) for value in embedding],
        created_at=created_at,
    )


def _row_to_candidate(row: dict[str, Any]) -> MemoryCandidate:
    """Convert a repository row dict into a MemoryCandidate."""
    created_at_raw = row.get("created_at", "")
    updated_at_raw = row.get("updated_at", "")
    created_at = (
        datetime.fromisoformat(created_at_raw)
        if isinstance(created_at_raw, str) and created_at_raw
        else datetime.now(UTC)
    )
    updated_at = (
        datetime.fromisoformat(updated_at_raw)
        if isinstance(updated_at_raw, str) and updated_at_raw
        else created_at
    )
    evidence = row.get("evidence")
    metadata = row.get("metadata")
    return MemoryCandidate(
        candidate_id=str(row.get("candidate_id", "")),
        scope_type=str(row.get("scope_type", "")),
        scope_id=str(row.get("scope_id", "")),
        kind=str(row.get("kind", "")),
        title=str(row.get("title", "")),
        content=str(row.get("content", "")),
        status=str(row.get("status", "pending")),
        confidence=float(row.get("confidence", 0.5)),
        evidence=evidence if isinstance(evidence, dict) else {},
        metadata=metadata if isinstance(metadata, dict) else {},
        created_at=created_at,
        updated_at=updated_at,
    )


class SQLiteMemoryStore(MemoryStore):
    """SQLite-backed memory store using the memory repository."""

    def __init__(self, engine: DatabaseEngine) -> None:
        self._repo = SQLiteMemoryRepository(engine)
        self._engine = engine

    async def catalog_items(self, **kwargs: Any) -> list[MemoryItem]:
        from nahida_bot.db.repositories.sqlite_memory_catalog import SQLiteMemoryCatalog

        return [
            _row_to_item(row)
            for row in await SQLiteMemoryCatalog(self._engine).select(**kwargs)
        ]

    async def inspect_overview(
        self, scope_type: str = "", scope_id: str = ""
    ) -> dict[str, Any]:
        from nahida_bot.db.repositories.sqlite_memory_inspection import (
            SQLiteMemoryInspection,
        )

        return await SQLiteMemoryInspection(self._engine).overview(scope_type, scope_id)

    async def inspect_item(self, item_id: str) -> MemoryItem | None:
        from nahida_bot.db.repositories.sqlite_memory_inspection import (
            SQLiteMemoryInspection,
        )

        row = await SQLiteMemoryInspection(self._engine).item(item_id)
        return _row_to_item(row) if row else None

    async def related_items(self, item_ids: list[str]) -> list[MemoryItem]:
        return [
            _row_to_item(row) for row in await self._repo.related_memory_items(item_ids)
        ]

    async def get_memory_revision(self) -> int:
        return await self._repo.get_memory_revision()

    async def list_category_items(
        self,
        query: str,
        *,
        category: str,
        scope_type: str | None,
        scope_id: str | None,
        limit: int,
    ) -> list[MemoryItem]:
        rows = await self._repo.search_memory_literal(
            query,
            category=category,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )
        return [_row_to_item(row) for row in rows]

    async def search_items_shared_account(
        self, query: str, *, account_key: str, limit: int
    ) -> list[MemoryItem]:
        """Confirmed links share portable private memories, never secret-like ones."""
        fts_query = build_fts_query(query)
        rows = (
            await self._repo.search_memory_items(
                fts_query,
                scope_type="account",
                scope_id=account_key,
                limit=limit,
                shared_account=True,
            )
            if fts_query
            else []
        )
        if not rows:
            rows = await self._repo.search_memory_literal(
                query,
                scope_type="account",
                scope_id=account_key,
                limit=limit,
                portable_only=True,
                exclude_secret_like=True,
            )
        return [_row_to_item(row) for row in rows]

    async def memory_identity(self, account_key: str) -> tuple[str | None, list[str]]:
        """Only committed links expand personal recall; candidates never do."""
        async with self._engine.write_lock:
            row = await self._engine.fetch_one(
                "SELECT pa.person_id FROM person_accounts pa JOIN persons p USING(person_id) "
                "WHERE pa.account_key=? AND pa.status='active' AND p.status='active'",
                (account_key,),
            )
            if row is None:
                return None, [account_key]
            rows = await self._engine.fetch_all(
                "SELECT account_key FROM person_accounts WHERE person_id=? AND status='active' ORDER BY account_key",
                (row["person_id"],),
            )
            channel = account_key.partition(":user:")[0]
            keys = [
                str(r["account_key"])
                for r in rows
                if str(r["account_key"]) == account_key
                or str(r["account_key"]).partition(":user:")[0] != channel
            ]
            return str(row["person_id"]), keys

    async def ensure_session(
        self,
        session_id: str,
        workspace_id: str | None = None,
        *,
        guard: Callable[[], None] | None = None,
    ) -> None:
        """Ensure a session exists before storing turns."""
        await self._repo.ensure_session(session_id, workspace_id, guard=guard)

    async def append_turn(self, session_id: str, turn: ConversationTurn) -> int:
        """Store a conversation turn with auto-extracted keywords."""
        keywords = extract_keywords(turn.content)
        created_at = (
            turn.created_at.astimezone(UTC).isoformat()
            if turn.created_at.tzinfo is not None
            else turn.created_at.replace(tzinfo=UTC).isoformat()
        )
        return await self._repo.append_turn(
            session_id,
            role=turn.role,
            content=turn.content,
            source=turn.source,
            metadata=turn.metadata,
            keywords=keywords,
            created_at=created_at,
        )

    async def commit_turns(
        self, session_id: str, commit_id: str, turns: list[ConversationTurn]
    ) -> list[int]:
        """Prepare keyword projections before taking the single SQLite write lock."""
        rows = [
            (
                turn.role,
                turn.content,
                turn.source,
                json.dumps(turn.metadata, ensure_ascii=False, sort_keys=True)
                if turn.metadata
                else None,
                extract_keywords(turn.content),
            )
            for turn in turns
        ]
        return await self._repo.commit_turns(session_id, commit_id, rows)

    async def search(
        self, session_id: str, query: str, *, limit: int = 10
    ) -> list[MemoryRecord]:
        """Search by query keywords with multi-keyword OR aggregation.

        Falls back to time-ordered retrieval when no keyword matches.
        """
        query_keywords = extract_keywords(query)
        if query_keywords:
            rows = await self._repo.search_by_keywords(
                session_id, query_keywords, limit=limit
            )
            if rows:
                turn_ids = [row["id"] for row in rows]
                kw_map = await self._repo.get_keywords_for_turns(turn_ids)
                return [
                    _row_to_record(row, keywords=kw_map.get(row["id"], []))
                    for row in rows
                ]

        # Fallback: return recent turns when no keyword match.
        rows = await self._repo.get_recent_turns(session_id, limit=limit)
        turn_ids = [row["id"] for row in rows]
        kw_map = await self._repo.get_keywords_for_turns(turn_ids)
        return [_row_to_record(row, keywords=kw_map.get(row["id"], [])) for row in rows]

    async def get_recent(
        self, session_id: str, *, limit: int = 50
    ) -> list[MemoryRecord]:
        """Retrieve recent turns in chronological order with keywords."""
        rows = await self._repo.get_recent_turns(session_id, limit=limit)
        turn_ids = [row["id"] for row in rows]
        kw_map = await self._repo.get_keywords_for_turns(turn_ids)
        return [_row_to_record(row, keywords=kw_map.get(row["id"], [])) for row in rows]

    async def get_recent_group_history(
        self, session_id: str, *, limit: int, dialogue_limit: int
    ) -> list[MemoryRecord]:
        rows = await self._repo.get_recent_group_turns(
            session_id,
            limit=limit,
            dialogue_limit=dialogue_limit,
            sources=GROUP_DIALOGUE_SOURCES,
        )
        return [_row_to_record(row) for row in rows]

    async def search_turns(
        self,
        query: str = "",
        *,
        chat_address: str = "",
        source: str = "",
        role: str = "",
        limit: int = 100,
    ) -> list[MemoryRecord]:
        """Search persisted turns across sessions for admin/debug views."""
        rows = await self._repo.search_turns(
            query,
            chat_address=chat_address,
            source=source,
            role=role,
            limit=limit,
        )
        return [_row_to_record(row) for row in rows]

    async def read_chat_turns(
        self,
        *,
        chat_address: str = "",
        session_id: str = "",
        query: str = "",
        since: datetime | None = None,
        until: datetime | None = None,
        before_turn_id: int | None = None,
        limit: int = 50,
    ) -> list[MemoryRecord]:
        rows = await self._repo.read_chat_turns(
            chat_address=chat_address,
            session_id=session_id,
            query=query,
            since=since,
            until=until,
            before_turn_id=before_turn_id,
            limit=limit,
        )
        return [_row_to_record(row) for row in rows]

    async def find_turn_by_message_id(
        self,
        message_id: str,
        *,
        chat_address: str = "",
        session_id: str = "",
    ) -> MemoryRecord | None:
        row = await self._repo.find_turn_by_message_id(
            message_id,
            chat_address=chat_address,
            session_id=session_id,
        )
        return _row_to_record(row) if row is not None else None

    async def read_turns_around(
        self,
        anchor_turn_id: int,
        *,
        chat_address: str = "",
        session_id: str = "",
        before: int = 5,
        after: int = 5,
    ) -> list[MemoryRecord]:
        rows = await self._repo.read_turns_around(
            anchor_turn_id,
            chat_address=chat_address,
            session_id=session_id,
            before=before,
            after=after,
        )
        return [_row_to_record(row) for row in rows]

    async def evict_before(self, cutoff: datetime) -> int:
        """Delete turns older than cutoff datetime."""
        return await self._repo.delete_turns_before(cutoff)

    async def clear_session(
        self, session_id: str, *, guard: Callable[[], None] | None = None
    ) -> int:
        """Delete all turns and keywords for a session."""
        return await self._repo.clear_session_turns(session_id, guard=guard)

    async def list_sessions(self, *, limit: int = 50) -> list[SessionSummary]:
        """List sessions with turn counts."""
        rows = await self._repo.list_sessions(limit=limit)
        return [
            SessionSummary(
                session_id=r["session_id"],
                workspace_id=r.get("workspace_id"),
                created_at=r.get("created_at", ""),
                last_active_at=r.get("last_active_at", ""),
                turn_count=r.get("turn_count", 0),
                metadata=r.get("metadata", {}),
            )
            for r in rows
        ]

    async def get_session_meta(self, session_id: str) -> dict[str, Any]:
        """Get session metadata."""
        return await self._repo.get_session_metadata(session_id)

    async def update_session_meta(
        self,
        session_id: str,
        updates: dict[str, Any],
        *,
        ensure: bool = False,
        guard: Callable[[], None] | None = None,
    ) -> None:
        """Merge updates into session metadata."""
        await self._repo.update_session_metadata(
            session_id, updates, ensure=ensure, guard=guard
        )

    async def set_error_notifications(self, session_id: str, mode: str) -> bool:
        return await self._repo.set_error_notifications(session_id, mode)

    async def patch_runtime_settings(
        self,
        session_id: str,
        updates: dict[str, Any],
        *,
        ensure: bool = False,
        guard: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        return await self._repo.patch_runtime_settings(
            session_id, updates, ensure=ensure, guard=guard
        )

    async def persist_active_session(self, chat_key: str, session_id: str) -> None:
        """Persist the active session override for a chat key."""
        await self._repo.set_active_session(chat_key, session_id)

    async def load_active_sessions(self) -> dict[str, str]:
        """Load all persisted session overrides."""
        return await self._repo.load_all_active_sessions()

    async def append_item(
        self,
        *,
        content: str,
        title: str = "",
        scope_type: str = SCOPE_TYPE_GLOBAL,
        scope_id: str = SCOPE_ID_GLOBAL,
        kind: str = "fact",
        source: str = "plugin",
        confidence: float = 1.0,
        importance: float = 0.5,
        sensitivity: str = "public",
        sensitivity_source: str = "default",
        evidence: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        item_id: str | None = None,
        parent_id: str = "",
        root_id: str = "",
        node_type: str = "leaf",
        path: str = "",
        source_id: str = "",
        visibility: str | None = None,
        about_type: str | None = None,
        about_id: str | None = None,
        origin_chat_id: str | None = None,
        trust_tier: str | None = None,
        pinned: bool | None = None,
    ) -> str:
        """Store a durable structured memory item and update the FTS index."""
        memory_id = item_id or f"mem_{uuid4().hex}"
        norm_sens = normalize_sensitivity(sensitivity)
        meta = dict(metadata or {})
        resolved_origin = derive_origin_chat_id(
            explicit_origin=origin_chat_id or "",
            scope_type=scope_type,
            scope_id=scope_id,
            metadata=meta,
        )
        resolved_about_type, resolved_about_id = derive_about(
            explicit_type=about_type or "",
            explicit_id=about_id or "",
            metadata=meta,
        )
        resolved_visibility = derive_visibility(
            explicit_visibility=visibility,
            scope_type=scope_type,
            scope_id=scope_id,
            sensitivity=norm_sens,
            portable=normalize_portable(meta.get("portable"), default=True),
            origin_chat_id=resolved_origin,
            relation=str(meta.get("relation", "") or ""),
            address_scope=str(meta.get("address_scope", "") or ""),
        )
        resolved_trust = (
            normalize_trust_tier(trust_tier)
            if trust_tier
            else derive_trust_tier(
                source=source,
                confidence_basis=str(meta.get("confidence_basis", "") or ""),
            )
        )
        resolved_pinned = (
            bool(pinned) if pinned is not None else bool(meta.get("pinned", False))
        )
        await self._repo.append_memory_item(
            item_id=memory_id,
            scope_type=scope_type,
            scope_id=scope_id,
            kind=kind,
            title=title,
            content=content,
            status="active",
            confidence=confidence,
            importance=importance,
            sensitivity=norm_sens,
            sensitivity_source=normalize_sensitivity_source(sensitivity_source),
            source=source,
            evidence=evidence,
            metadata=metadata,
            title_index=tokenize_for_fts(title),
            content_index=tokenize_for_fts(content),
            parent_id=parent_id,
            root_id=root_id,
            node_type=node_type,
            path=path,
            source_id=source_id,
            visibility=resolved_visibility,
            about_type=resolved_about_type,
            about_id=resolved_about_id,
            origin_chat_id=resolved_origin,
            trust_tier=resolved_trust,
            pinned=resolved_pinned,
        )
        return memory_id

    async def get_turns_after(
        self, session_id: str, after_id: int, *, limit: int = 40
    ) -> list[MemoryRecord]:
        return [
            _row_to_record(row)
            for row in await self._repo.get_turns_after(
                session_id, after_id, limit=limit
            )
        ]

    async def get_turns_by_ids(self, ids: list[int]) -> list[MemoryRecord]:
        return [_row_to_record(row) for row in await self._repo.get_turns_by_ids(ids)]

    async def apply_memory_changes(
        self,
        changes: MemoryChanges,
        *,
        session_id: str = "",
        expected_turn_id: int | None = None,
        last_turn_id: int = 0,
        expected_reset_at: str | None = None,
        required_turn_ids: list[int] | None = None,
        approval_id: str | None = None,
        guard: Callable[[], None] | None = None,
    ) -> int:
        from dataclasses import asdict
        import json

        def fields(value: Any) -> dict[str, Any]:
            row = asdict(value)
            row["created_at"] = value.created_at.isoformat()
            row["updated_at"] = value.updated_at.isoformat()
            for key in ("metadata", "evidence"):
                row[key + "_json"] = json.dumps(row.pop(key), ensure_ascii=False)
            return row

        items = []
        for item in changes.additions:
            row = fields(item)
            row["pinned"] = int(bool(item.pinned))
            row.update(
                title_index=tokenize_for_fts(item.title),
                content_index=tokenize_for_fts(item.content),
            )
            items.append(row)
        return await self._repo.apply_memory_changes(
            items,
            [fields(candidate) for candidate in changes.candidates],
            changes.archives,
            session_id=session_id,
            expected_turn_id=expected_turn_id,
            last_turn_id=last_turn_id,
            expected_reset_at=expected_reset_at,
            required_turn_ids=required_turn_ids,
            approval_id=approval_id,
            guard=guard,
        )

    async def list_sessions_pending_dream(
        self, *, limit: int = 20
    ) -> list[SessionSummary]:
        """List sessions with turns waiting past their dreaming watermark."""
        rows = await self._repo.list_sessions_pending_dream(limit=limit)
        results: list[SessionSummary] = []
        for row in rows:
            raw_meta = row.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            results.append(
                SessionSummary(
                    session_id=str(row.get("session_id", "")),
                    workspace_id=row.get("workspace_id"),
                    created_at=str(row.get("created_at", "")),
                    last_active_at=str(row.get("last_active_at", "")),
                    turn_count=int(row.get("turn_count", 0)),
                    metadata=meta,
                )
            )
        return results

    async def search_items(
        self,
        query: str = "",
        *,
        scope_type: str | None = SCOPE_TYPE_GLOBAL,
        scope_id: str | None = SCOPE_ID_GLOBAL,
        limit: int = 10,
    ) -> list[MemoryItem]:
        """Search durable items, optionally filtering scope type and/or id."""
        fts_query = build_fts_query(query)
        if fts_query:
            rows = await self._repo.search_memory_items(
                fts_query,
                scope_type=scope_type,
                scope_id=scope_id,
                limit=limit,
            )
        else:
            rows = await self._repo.list_memory_items(
                scope_type=scope_type,
                scope_id=scope_id,
                limit=limit,
            )
        if query.strip() and (not fts_query or not rows):
            rows = await self._repo.search_memory_literal(
                query.strip(),
                scope_type=scope_type,
                scope_id=scope_id,
                limit=limit,
                public_only=False,
                portable_only=False,
            )
        return [_row_to_item(row) for row in rows]

    async def archive_item(self, item_id: str) -> bool:
        """Archive a durable memory item."""
        return await self._repo.archive_memory_item(item_id)

    async def get_items_by_ids(self, item_ids: list[str]) -> list[MemoryItem]:
        """Return active durable items by id in input order."""
        rows = await self._repo.get_memory_items_by_ids(item_ids)
        return [_row_to_item(row) for row in rows]

    async def search_items_public(
        self,
        query: str = "",
        *,
        scope_type: str = SCOPE_TYPE_GLOBAL,
        scope_id: str = SCOPE_ID_GLOBAL,
        limit: int = 10,
    ) -> list[MemoryItem]:
        """Search active public items within one exact scope."""
        fts_query = build_fts_query(query)
        if fts_query:
            rows = await self._repo.search_memory_items_public_scoped(
                fts_query,
                scope_type=scope_type,
                scope_id=scope_id,
                limit=limit,
            )
        else:
            rows = await self._repo.list_memory_items_public_scoped(
                scope_type=scope_type,
                scope_id=scope_id,
                limit=limit,
            )
        if query.strip() and (not fts_query or not rows):
            rows = await self._repo.search_memory_literal(
                query.strip(),
                scope_type=scope_type,
                scope_id=scope_id,
                limit=limit,
                public_only=True,
                portable_only=False,
            )
        return [_row_to_item(row) for row in rows]

    async def list_public_items(
        self,
        *,
        scope_type: str = SCOPE_TYPE_GLOBAL,
        scope_id: str = SCOPE_ID_GLOBAL,
        limit: int = 40,
    ) -> list[MemoryItem]:
        """List active PUBLIC items for a scope (SQL-level sensitivity filter).

        The Markdown projection (the agent's grep-fallback recall surface) uses
        this so restricted items are excluded before the LIMIT — a heap of
        private/secret_like items can't starve public items out of the projection
        budget, and the leak fixed in ``96860d7`` is structurally impossible.
        """
        rows = await self._repo.list_memory_items_public_scoped(
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )
        return [_row_to_item(row) for row in rows]

    async def search_items_public_all_scopes(
        self,
        query: str = "",
        *,
        limit: int = 10,
        attributed_only: bool = False,
    ) -> list[MemoryItem]:
        """Soft-scope recall (Piece A2): public portable items, all scopes.

        Admits only ``sensitivity='public'`` items that do not set
        ``metadata.portable=false``, enforced at the SQL layer by the
        repository. The retrieval adapter dedupes these against the in-scope
        cascade by ``item_id``.
        """
        fts_query = build_fts_query(query)
        if fts_query:
            rows = await self._repo.search_memory_items_public_all_scopes(
                fts_query, limit=limit, attributed_only=attributed_only
            )
        else:
            rows = await self._repo.list_memory_items_public_all_scopes(
                limit=limit, attributed_only=attributed_only
            )
        if query.strip() and (not fts_query or not rows):
            rows = await self._repo.search_memory_literal(
                query.strip(),
                scope_type=None,
                scope_id=None,
                limit=limit,
                public_only=True,
                portable_only=True,
                attributed_only=attributed_only,
            )
        return [_row_to_item(row) for row in rows]

    async def search_items_for_viewer(
        self,
        query: str = "",
        *,
        viewer: MemoryViewer,
        limit: int = 10,
    ) -> list[MemoryItem]:
        """Search durable items using the unified V3 4-value SQL visibility predicate."""
        fts_query = build_fts_query(query)
        if fts_query:
            rows = await self._repo.search_memory_items_for_viewer(
                fts_query, viewer=viewer, limit=limit
            )
        else:
            rows = await self._repo.list_memory_items_for_viewer(
                viewer=viewer, limit=limit
            )
        if query.strip() and (not fts_query or not rows):
            rows = await self._repo.search_memory_literal_for_viewer(
                query.strip(), viewer=viewer, limit=limit
            )
        return [_row_to_item(row) for row in rows]

    async def search_items_vector_for_viewer(
        self,
        query: str,
        provider: EmbeddingProvider,
        *,
        viewer: MemoryViewer,
        limit: int = 10,
        vector_index: VectorIndex | None = None,
    ) -> list[MemoryItem]:
        """Search embeddings visible to *viewer* with model/dimension isolation."""
        embedded = await provider.embed_texts([query])
        if not embedded or not embedded[0].embedding:
            return []
        query_embedding = embedded[0].embedding
        active_provider_id = embedded[0].provider_id
        active_model = embedded[0].model
        active_dim = len(query_embedding)

        if vector_index is not None:
            hits = await vector_index.search(query_embedding, limit=max(limit * 4, 24))
            hit_emb_ids = [hit.embedding_id for hit in hits if hit.embedding_id]
            if hit_emb_ids:
                valid_emb_ids = await self._repo.filter_embedding_ids_for_model(
                    hit_emb_ids,
                    provider_id=active_provider_id,
                    model=active_model,
                    dimensions=active_dim,
                )
                hits = [
                    hit
                    for hit in hits
                    if not hit.embedding_id or hit.embedding_id in valid_emb_ids
                ]
            score_by_id = {hit.item_id: hit.score for hit in hits}
            rows = await self._repo.get_memory_items_by_ids(
                [hit.item_id for hit in hits]
            )
            items = [
                replace(item, score=score_by_id.get(item.item_id, 0.0))
                for row in rows
                if item_visible_to_viewer((item := _row_to_item(row)), viewer)
            ]
            if len(items) >= limit:
                return items[:limit]

        rows = await self._repo.list_memory_embeddings_for_viewer(
            provider_id=active_provider_id,
            model=active_model,
            dimensions=active_dim,
            viewer=viewer,
        )
        embeddings = [_row_to_embedding(row) for row in rows]
        ranked = rank_by_cosine(
            query_embedding,
            ((embedding.item_id, embedding.embedding) for embedding in embeddings),
            limit=limit,
        )
        rows_by_rank = await self._repo.get_memory_items_by_ids(
            [item_id for item_id, _score in ranked]
        )
        score_by_id = {item_id: score for item_id, score in ranked}
        return [
            replace(item, score=score_by_id.get(item.item_id, 0.0))
            for row in rows_by_rank
            if item_visible_to_viewer((item := _row_to_item(row)), viewer)
        ]

    async def select_working_profile(
        self,
        *,
        viewer: MemoryViewer,
        subject_pairs: list[tuple[str, str]],
        limit_addresses: int = 20,
        limit_pinned: int = 10,
    ) -> tuple[list[MemoryItem], list[MemoryItem]]:
        """Return deterministic ``(address_items, pinned_items)`` for Working Profile."""
        addr_rows, pin_rows = await self._repo.select_working_profile_items(
            viewer=viewer,
            subject_pairs=subject_pairs,
            limit_addresses=limit_addresses,
            limit_pinned=limit_pinned,
        )
        return (
            [_row_to_item(row) for row in addr_rows],
            [_row_to_item(row) for row in pin_rows],
        )

    async def set_item_pinned(self, item_id: str, pinned: bool) -> bool:
        """Toggle Working Profile pin state on an active memory item."""
        return await self._repo.update_memory_item_pinned(item_id, pinned)

    async def get_candidate(self, candidate_id: str) -> MemoryCandidate | None:
        """Fetch a single consolidation candidate by id."""
        row = await self._repo.get_memory_candidate(candidate_id)
        return _row_to_candidate(row) if row is not None else None

    async def update_candidate_status(
        self,
        candidate_id: str,
        status: str,
        *,
        expected_status: str | None = None,
    ) -> bool:
        """Update a consolidation candidate status."""
        return await self._repo.update_memory_candidate_status(
            candidate_id, status, expected_status=expected_status
        )

    async def search_items_public_attributed_all_scopes(
        self, query: str = "", *, limit: int = 10
    ) -> list[MemoryItem]:
        return await self.search_items_public_all_scopes(
            query, limit=limit, attributed_only=True
        )

    async def append_candidate(
        self,
        *,
        candidate_id: str,
        content: str,
        title: str = "",
        scope_type: str = SCOPE_TYPE_GLOBAL,
        scope_id: str = SCOPE_ID_GLOBAL,
        kind: str = "fact",
        status: str = "pending",
        confidence: float = 0.5,
        evidence: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Store a memory consolidation candidate for audit/review."""
        return await self._repo.append_memory_candidate(
            candidate_id=candidate_id,
            scope_type=scope_type,
            scope_id=scope_id,
            kind=kind,
            title=title,
            content=content,
            status=status,
            confidence=confidence,
            evidence=evidence,
            metadata=metadata,
        )

    async def list_candidates(
        self,
        *,
        status: str | None = None,
        scope_type: str | None = SCOPE_TYPE_GLOBAL,
        scope_id: str | None = SCOPE_ID_GLOBAL,
        limit: int = 20,
    ) -> list[MemoryCandidate]:
        """List memory consolidation candidates."""
        rows = await self._repo.list_memory_candidates(
            status=status,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )
        return [_row_to_candidate(row) for row in rows]

    async def mark_candidate_applied(self, candidate_id: str) -> bool:
        """Mark a consolidation candidate as applied."""
        return await self._repo.update_memory_candidate_status(
            candidate_id, "auto_applied"
        )

    async def upsert_item_embedding(
        self,
        item_id: str,
        embedding: list[float],
        *,
        provider_id: str,
        model: str,
        content_hash: str,
        vector_index: VectorIndex | None = None,
    ) -> str:
        """Persist an embedding for a memory item and optional vector index."""
        embedding_id = stable_embedding_id(
            item_id,
            provider_id,
            model,
            f"{len(embedding)}:{content_hash}",
            prefix="emb",
        )
        await self._repo.upsert_memory_embedding(
            embedding_id=embedding_id,
            item_id=item_id,
            provider_id=provider_id,
            model=model,
            dimensions=len(embedding),
            content_hash=content_hash,
            embedding=embedding,
            indexed=False,
        )
        if vector_index is not None:
            await vector_index.upsert(
                [
                    VectorRecord(
                        embedding_id=embedding_id,
                        item_id=item_id,
                        embedding=embedding,
                    )
                ]
            )
            await self._repo.mark_memory_embeddings_indexed([embedding_id])
        return embedding_id

    async def reconcile_vector_index(
        self,
        provider: EmbeddingProvider,
        vector_index: VectorIndex | None,
        *,
        limit: int = 100,
    ) -> int:
        """Repair a bounded set of local vectors without contacting the provider."""
        if vector_index is None:
            return 0
        dimensions = int(getattr(provider, "dimensions", 0) or 0)
        unindexed_rows = await self._repo.list_unindexed_memory_embeddings(
            provider_id=provider.provider_id,
            model=provider.model,
            dimensions=dimensions,
            limit=limit,
        )
        records = [
            VectorRecord(
                embedding_id=emb.embedding_id,
                item_id=emb.item_id,
                embedding=emb.embedding,
            )
            for row in unindexed_rows
            if (emb := _row_to_embedding(row)).embedding
        ]
        if not records:
            return 0
        await vector_index.upsert(records)
        await self._repo.mark_memory_embeddings_indexed(
            [record.embedding_id for record in records]
        )
        return len(records)

    async def embed_items(
        self,
        provider: EmbeddingProvider,
        *,
        scope_type: str = SCOPE_TYPE_GLOBAL,
        scope_id: str = SCOPE_ID_GLOBAL,
        limit: int = 100,
        vector_index: VectorIndex | None = None,
    ) -> int:
        """Embed active memory items lacking a current embedding for this scope."""
        dimensions = int(getattr(provider, "dimensions", 0) or 0)
        await self.reconcile_vector_index(provider, vector_index, limit=limit)
        rows = await self._repo.list_memory_items_needing_embedding(
            provider_id=provider.provider_id,
            model=provider.model,
            dimensions=dimensions,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )
        items = [_row_to_item(row) for row in rows]
        return await self._embed_pending_items(provider, items, vector_index)

    async def embed_items_all_scopes(
        self,
        provider: EmbeddingProvider,
        *,
        limit: int = 100,
        vector_index: VectorIndex | None = None,
    ) -> int:
        """Embed active memory items lacking a current embedding across all scopes."""
        dimensions = int(getattr(provider, "dimensions", 0) or 0)
        await self.reconcile_vector_index(provider, vector_index, limit=limit)
        rows = await self._repo.list_memory_items_needing_embedding(
            provider_id=provider.provider_id,
            model=provider.model,
            dimensions=dimensions,
            limit=limit,
        )
        items = [_row_to_item(row) for row in rows]
        return await self._embed_pending_items(provider, items, vector_index)

    async def _embed_pending_items(
        self,
        provider: EmbeddingProvider,
        items: list[MemoryItem],
        vector_index: VectorIndex | None,
    ) -> int:
        """SQL has already filtered out current hashes before applying LIMIT."""
        pending = [
            (item, memory_embedding_text(item.title, item.content)) for item in items
        ]
        if not pending:
            return 0
        results = await provider.embed_texts([text for _, text in pending])
        count = 0
        for (item, text), result in zip(pending, results, strict=False):
            if not result.embedding:
                continue
            await self.upsert_item_embedding(
                item.item_id,
                result.embedding,
                provider_id=result.provider_id,
                model=result.model,
                content_hash=memory_text_hash(text),
                vector_index=vector_index,
            )
            count += 1
        return count

    async def search_items_vector(
        self,
        query: str,
        provider: EmbeddingProvider,
        *,
        scope_type: str = SCOPE_TYPE_GLOBAL,
        scope_id: str = SCOPE_ID_GLOBAL,
        limit: int = 10,
        vector_index: VectorIndex | None = None,
    ) -> list[MemoryItem]:
        """Search memory items by cosine similarity over persisted embeddings."""
        embedded = await provider.embed_texts([query])
        if not embedded or not embedded[0].embedding:
            return []
        query_embedding = embedded[0].embedding
        active_provider_id = embedded[0].provider_id
        active_model = embedded[0].model
        active_dim = len(query_embedding)

        if vector_index is not None:
            hits = await vector_index.search(
                query_embedding, limit=max(limit * 3, limit)
            )
            hit_emb_ids = [hit.embedding_id for hit in hits if hit.embedding_id]
            if hit_emb_ids:
                valid_emb_ids = await self._repo.filter_embedding_ids_for_model(
                    hit_emb_ids,
                    provider_id=active_provider_id,
                    model=active_model,
                    dimensions=active_dim,
                )
                hits = [
                    hit
                    for hit in hits
                    if not hit.embedding_id or hit.embedding_id in valid_emb_ids
                ]
            score_by_id = {hit.item_id: hit.score for hit in hits}
            rows = await self._repo.get_memory_items_by_ids(
                [hit.item_id for hit in hits]
            )
            items = [
                replace(
                    _row_to_item(row),
                    score=score_by_id.get(str(row["item_id"]), 0.0),
                )
                for row in rows
                if row.get("scope_type") == scope_type
                and row.get("scope_id") == scope_id
            ]
            if len(items) >= limit:
                return items[:limit]
            # A small authorized scope may be absent from the global KNN pool.
            # Fall back to scoped stored vectors rather than returning a false miss.

        rows = await self._repo.list_memory_embeddings(
            provider_id=embedded[0].provider_id,
            model=embedded[0].model,
            dimensions=len(query_embedding),
            scope_type=scope_type,
            scope_id=scope_id,
        )
        embeddings = [_row_to_embedding(row) for row in rows]
        ranked = rank_by_cosine(
            query_embedding,
            ((embedding.item_id, embedding.embedding) for embedding in embeddings),
            limit=limit,
        )
        rows_by_rank = await self._repo.get_memory_items_by_ids(
            [item_id for item_id, _score in ranked]
        )
        score_by_id = {item_id: score for item_id, score in ranked}
        return [
            replace(_row_to_item(row), score=score_by_id.get(str(row["item_id"]), 0.0))
            for row in rows_by_rank
        ]

    async def search_items_hybrid(
        self,
        query: str,
        provider: EmbeddingProvider | None = None,
        *,
        scope_type: str = SCOPE_TYPE_GLOBAL,
        scope_id: str = SCOPE_ID_GLOBAL,
        limit: int = 10,
        vector_index: VectorIndex | None = None,
    ) -> list[MemoryItem]:
        """Search memory items with FTS BM25 plus optional vector RRF fusion."""
        candidate_limit = (
            hybrid_candidate_limit(limit) if provider is not None else limit
        )
        fts_items = await self.search_items(
            query,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=candidate_limit,
        )
        if provider is None:
            return fts_items

        vector_items = await self.search_items_vector(
            query,
            provider,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=candidate_limit,
            vector_index=vector_index,
        )
        if not vector_items:
            return fts_items[:limit]
        if not fts_items:
            return vector_items[:limit]

        fused = fuse_hybrid_rankings(
            [item.item_id for item in fts_items],
            [item.item_id for item in vector_items],
            limit=limit,
        )
        rows = await self._repo.get_memory_items_by_ids(
            [item_id for item_id, _score in fused]
        )
        score_by_id = dict(fused)
        return [
            replace(_row_to_item(row), score=score_by_id.get(str(row["item_id"]), 0.0))
            for row in rows
        ]

    # ── Hierarchy (Phase 3b) ────────────────────────────────────

    async def get_children(
        self,
        parent_id: str,
        *,
        scope_type: str | None = None,
        scope_id: str | None = None,
        limit: int = 50,
    ) -> list[MemoryItem]:
        """Return direct children of a parent memory item."""
        rows = await self._repo.get_memory_children(
            parent_id,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )
        return [_row_to_item(row) for row in rows]

    async def get_descendants(
        self,
        node_id: str,
        *,
        limit: int = 100,
    ) -> list[MemoryItem]:
        """Return a node and all its descendants."""
        rows = await self._repo.get_memory_descendants(node_id, limit=limit)
        return [_row_to_item(row) for row in rows]

    async def get_parents(self, node_id: str) -> list[MemoryItem]:
        """Walk up the parent chain for a memory item."""
        rows = await self._repo.get_memory_parents(node_id)
        return [_row_to_item(row) for row in rows]
