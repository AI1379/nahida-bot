"""SQLite memory repository for conversation turn persistence."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from nahida_bot.agent.memory.visibility import MemoryViewer, build_visibility_sql
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.coordination import CoordinationConflict


_ITEM_COLS = (
    "item_id, scope_type, scope_id, kind, title, content, status, "
    "confidence, importance, sensitivity, sensitivity_source, source, "
    "evidence_json, metadata_json, created_at, updated_at, "
    "parent_id, root_id, node_type, path, source_id, "
    "visibility, about_type, about_id, origin_chat_id, trust_tier, pinned"
)
_ITEM_COLS_MI = ", ".join(f"mi.{col.strip()}" for col in _ITEM_COLS.split(","))


_PORTABLE_SQL = (
    "COALESCE(lower(trim(CAST(json_extract(metadata_json, '$.portable') AS TEXT))), '1') "
    "NOT IN ('0', 'false', 'no', 'off')"
)
_PORTABLE_SQL_MI = (
    "COALESCE(lower(trim(CAST(json_extract(mi.metadata_json, '$.portable') AS TEXT))), '1') "
    "NOT IN ('0', 'false', 'no', 'off')"
)


def _utc_now_iso() -> str:
    """Return the current UTC time as an aware ISO8601 string."""
    return datetime.now(UTC).isoformat()


def _like_pattern(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _like_prefix(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


class SQLiteMemoryRepository:
    """Typed SQLite data access for session and conversation turn storage."""

    def __init__(self, engine: DatabaseEngine) -> None:
        self._engine = engine

    async def get_turns_after(
        self, session_id: str, after_id: int, *, limit: int
    ) -> list[dict[str, Any]]:
        rows = await self._engine.fetch_all(
            "SELECT * FROM memory_turns WHERE session_id = ? AND id > ? ORDER BY id LIMIT ?",
            (session_id, after_id, limit),
        )
        return [self._row_to_dict(row) for row in rows]

    async def get_turns_by_ids(self, ids: list[int]) -> list[dict[str, Any]]:
        if not ids or len(ids) > 100 or any(type(i) is not int for i in ids):
            return []
        rows = await self._engine.fetch_all(
            f"SELECT * FROM memory_turns WHERE id IN ({','.join('?' for _ in ids)}) ORDER BY id",
            tuple(ids),
        )
        return [self._row_to_dict(row) for row in rows]

    async def search_memory_literal(
        self,
        query: str,
        *,
        scope_type: str | None,
        scope_id: str | None,
        limit: int,
        public_only: bool = False,
        portable_only: bool = False,
        attributed_only: bool = False,
        exclude_secret_like: bool = False,
        category: str = "",
    ) -> list[dict[str, Any]]:
        conditions = [
            "status = 'active'",
            "(instr(lower(content), lower(?)) > 0 OR instr(lower(title), lower(?)) > 0)",
        ]
        params: list[Any] = [query, query]
        if category:
            subject_kind = "COALESCE(json_extract(metadata_json,'$.attribution.subject.kind'),'unknown')"
            conditions.append(
                f"{subject_kind} IN ('account','person')"
                if category == "person"
                else f"{subject_kind}=?"
            )
            if category != "person":
                params.append(category)
        for name, value in (("scope_type", scope_type), ("scope_id", scope_id)):
            if value is not None:
                conditions.append(f"{name} = ?")
                params.append(value)
        if public_only:
            conditions.append("sensitivity = 'public'")
        if exclude_secret_like:
            conditions.append("sensitivity != 'secret_like'")
        if attributed_only:
            conditions.append(
                "json_extract(metadata_json, '$.attribution.subject.kind') IN ('bot','environment','account','person','chat','relationship')"
            )
        if portable_only:
            conditions.append(_PORTABLE_SQL)
        rows = await self._engine.fetch_all(
            "SELECT *, 0.0 AS score FROM memory_items WHERE "
            + " AND ".join(conditions)
            + " ORDER BY importance DESC, updated_at DESC LIMIT ?",
            (*params, limit),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def apply_memory_changes(
        self,
        items: list[dict[str, Any]],
        candidates: list[dict[str, Any]],
        archives: list[str],
        *,
        session_id: str = "",
        expected_turn_id: int | None = None,
        last_turn_id: int = 0,
        expected_reset_at: str | None = None,
        required_turn_ids: list[int] | None = None,
        approval_id: str | None = None,
        guard: Callable[[], None] | None = None,
    ) -> int:
        """Commit a prepared batch and its checkpoint together; -1 is stale."""
        async with self._engine.write_transaction(guard=guard):
            metadata = (
                await self.get_session_metadata(session_id)
                if expected_turn_id is not None or expected_reset_at is not None
                else {}
            )
            if (
                expected_turn_id is not None
                and int(metadata.get("memory_dream_last_turn_id", 0))
                != expected_turn_id
            ):
                return -1
            if (
                expected_reset_at is not None
                and str(metadata.get("history_reset_at") or "") != expected_reset_at
            ):
                return -1
            if required_turn_ids:
                unique_ids = list(dict.fromkeys(required_turn_ids))
                placeholders = ",".join("?" for _ in unique_ids)
                row = await self._engine.fetch_one(
                    f"SELECT COUNT(*) AS cnt FROM memory_turns "
                    f"WHERE session_id = ? AND id IN ({placeholders})",
                    (session_id, *unique_ids),
                )
                if row is None or int(row["cnt"]) != len(unique_ids):
                    return -1
            for item_id in archives:
                target = await self._engine.fetch_one(
                    "SELECT status FROM memory_items WHERE item_id=?",
                    (item_id,),
                )
                if approval_id is not None:
                    if target is None or target["status"] not in {"active", "archived"}:
                        raise ValueError("Archive candidate has no valid target")
                elif target is None or target["status"] != "active":
                    return -1
            if approval_id is not None:
                claim = await self._engine.execute(
                    "UPDATE memory_candidates SET status='accepted', updated_at=? "
                    "WHERE candidate_id=? AND status='pending'",
                    (_utc_now_iso(), approval_id),
                )
                if claim.rowcount != 1:
                    raise ValueError(f"Candidate {approval_id} is no longer pending")
            if guard is not None:
                guard()
            for item in items:
                await self._insert_prepared_item(item)
            for candidate in candidates:
                columns = (
                    "candidate_id",
                    "scope_type",
                    "scope_id",
                    "kind",
                    "title",
                    "content",
                    "status",
                    "confidence",
                    "evidence_json",
                    "metadata_json",
                    "created_at",
                    "updated_at",
                )
                await self._engine.execute(
                    f"INSERT INTO memory_candidates ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                    tuple(candidate[name] for name in columns),
                )
            archived = 0
            for item_id in archives:
                cursor = await self._engine.execute(
                    "UPDATE memory_items SET status='archived', updated_at=? WHERE item_id=? AND status='active'",
                    (_utc_now_iso(), item_id),
                )
                archived += cursor.rowcount
            if expected_turn_id is not None:
                metadata.update(
                    memory_dream_last_turn_id=last_turn_id,
                    memory_dream_last_at=_utc_now_iso(),
                    memory_dream_error="",
                    memory_dream_retry_at="",
                )
                cursor = await self._engine.execute(
                    "UPDATE sessions SET metadata_json=? WHERE session_id=?",
                    (json.dumps(metadata, ensure_ascii=False), session_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError("memory batch session no longer exists")
            return len(items) + archived

    async def _insert_prepared_item(self, item: dict[str, Any]) -> None:
        columns = (
            "item_id",
            "scope_type",
            "scope_id",
            "kind",
            "title",
            "content",
            "status",
            "confidence",
            "importance",
            "sensitivity",
            "sensitivity_source",
            "source",
            "evidence_json",
            "metadata_json",
            "created_at",
            "updated_at",
            "parent_id",
            "root_id",
            "node_type",
            "path",
            "source_id",
            "visibility",
            "about_type",
            "about_id",
            "origin_chat_id",
            "trust_tier",
            "pinned",
        )
        defaults: dict[str, Any] = {
            "visibility": "shared",
            "about_type": "unknown",
            "about_id": "",
            "origin_chat_id": "",
            "trust_tier": "reported",
            "pinned": 0,
        }
        values = tuple(
            int(bool(item.get(name, 0)))
            if name == "pinned"
            else item.get(name, defaults.get(name))
            for name in columns
        )
        await self._engine.execute(
            f"INSERT INTO memory_items ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
            values,
        )
        await self._engine.execute(
            "INSERT INTO memory_item_fts (item_id, scope_type, scope_id, title_index, content_index) VALUES (?, ?, ?, ?, ?)",
            tuple(
                item[name]
                for name in (
                    "item_id",
                    "scope_type",
                    "scope_id",
                    "title_index",
                    "content_index",
                )
            ),
        )

    def _session_write(
        self, guard: Callable[[], None] | None
    ) -> AbstractAsyncContextManager[object]:
        # Preserve the host's implicit transaction and explicit commit points.
        # A revocable call needs rollback and a final check before committing.
        if guard is None:
            return self._engine.write_lock
        return self._engine.write_transaction(guard=guard)

    async def ensure_session(
        self,
        session_id: str,
        workspace_id: str | None = None,
        *,
        guard: Callable[[], None] | None = None,
    ) -> None:
        """Insert a session row if it does not exist, refresh last_active_at."""
        async with self._session_write(guard):
            await self._ensure_session(session_id, workspace_id)
            if guard is None:
                await self._engine.db.commit()

    async def _ensure_session(
        self, session_id: str, workspace_id: str | None = None
    ) -> None:
        """Join the caller's transaction so a rejected edit leaves no new session."""
        now_iso = _utc_now_iso()
        await self._engine.execute(
            "INSERT INTO sessions (session_id, workspace_id, created_at, last_active_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET last_active_at = excluded.last_active_at",
            (session_id, workspace_id, now_iso, now_iso),
        )

    async def append_turn(
        self,
        session_id: str,
        *,
        role: str,
        content: str,
        source: str = "",
        metadata: dict[str, Any] | None = None,
        keywords: list[str] | None = None,
        created_at: str | None = None,
    ) -> int:
        """Store a conversation turn and return its auto-generated id."""
        metadata_json = json.dumps(metadata, ensure_ascii=False) if metadata else None

        async with self._engine.write_transaction():
            return await self._insert_turn(
                session_id,
                role,
                content,
                source,
                metadata_json,
                keywords,
                created_at=created_at,
            )

    async def _insert_turn(
        self,
        session_id: str,
        role: str,
        content: str,
        source: str,
        metadata_json: str | None,
        keywords: list[str] | None,
        *,
        created_at: str | None = None,
    ) -> int:
        ts = created_at or _utc_now_iso()
        cursor = await self._engine.execute(
            "INSERT INTO memory_turns "
            "(session_id, role, content, source, metadata_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, role, content, source, metadata_json, ts),
        )
        if cursor.rowcount != 1 or cursor.lastrowid is None:
            raise RuntimeError("Missing turn insert receipt")
        if keywords:
            await self._insert_keywords(cursor.lastrowid, keywords)
        return cursor.lastrowid

    async def commit_turns(
        self,
        session_id: str,
        commit_id: str,
        rows: list[tuple[str, str, str, str | None, list[str]]],
    ) -> list[int]:
        """Append one projection and its replay receipt in a single transaction."""
        if not commit_id or not rows:
            raise ValueError("Expected a commit key and at least one turn")
        fingerprint = hashlib.sha256(
            json.dumps([session_id, rows], separators=(",", ":")).encode()
        ).hexdigest()
        async with self._engine.write_transaction():
            row = await self._engine.fetch_one(
                "SELECT fingerprint, turn_ids FROM coordination_turn_commits WHERE commit_id=?",
                (commit_id,),
            )
            if row:
                if row["fingerprint"] != fingerprint:
                    raise CoordinationConflict("Rebound turn commit key")
                return json.loads(row["turn_ids"])
            turn_ids = [await self._insert_turn(session_id, *values) for values in rows]
            receipt = await self._engine.execute(
                "INSERT INTO coordination_turn_commits(commit_id, fingerprint, turn_ids) VALUES(?,?,?)",
                (commit_id, fingerprint, json.dumps(turn_ids)),
            )
            if receipt.rowcount != 1:
                raise CoordinationConflict("Missing turn commit receipt")
            return turn_ids

    async def get_recent_turns(
        self, session_id: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Return recent turns for a session, newest last (chronological order)."""
        rows = await self._engine.fetch_all(
            "SELECT id, session_id, role, content, source, metadata_json, created_at "
            "FROM memory_turns "
            "WHERE session_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (session_id, limit),
        )
        return [self._row_to_dict(row) for row in reversed(rows)]

    async def get_recent_group_turns(
        self,
        session_id: str,
        *,
        limit: int,
        dialogue_limit: int,
        sources: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        """Select both windows from the same SQLite snapshot before merging by turn ID."""
        placeholders = ",".join("?" for _ in sources)
        rows = await self._engine.fetch_all(
            "WITH recent AS (SELECT id FROM memory_turns WHERE session_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT ?), "
            "dialogue AS (SELECT id FROM memory_turns WHERE session_id=? "
            f"AND source IN ({placeholders}) AND role IN ('user','assistant') "
            "AND COALESCE(json_extract(CASE WHEN json_valid(metadata_json) THEN metadata_json END,"
            "'$.observed_only'),0)=0 "
            "ORDER BY created_at DESC, id DESC LIMIT ?) "
            "SELECT * FROM memory_turns WHERE id IN "
            "(SELECT id FROM recent UNION ALL SELECT id FROM dialogue) "
            "ORDER BY created_at, id",
            (session_id, limit, session_id, *sources, dialogue_limit),
        )
        return [self._row_to_dict(row) for row in rows]

    async def search_by_keywords(
        self, session_id: str, keywords: list[str], *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Search turns matching *any* of the given keywords (OR), ranked by match count."""
        if not keywords:
            return []
        placeholders = ",".join("?" for _ in keywords)
        params: list[Any] = [session_id] + [kw.lower() for kw in keywords] + [limit]
        rows = await self._engine.fetch_all(
            "SELECT t.id, t.session_id, t.role, t.content, "
            "t.source, t.metadata_json, t.created_at, "
            "COUNT(DISTINCT mk.keyword) AS match_count "
            "FROM memory_turns t "
            "JOIN memory_keywords mk ON mk.turn_id = t.id "
            "WHERE t.session_id = ? AND mk.keyword IN (" + placeholders + ") "
            "GROUP BY t.id "
            "ORDER BY match_count DESC, t.created_at DESC LIMIT ?",
            tuple(params),
        )
        return [self._row_to_dict(row) for row in rows]

    async def get_keywords_for_turns(self, turn_ids: list[int]) -> dict[int, list[str]]:
        """Bulk-fetch keywords for multiple turns."""
        if not turn_ids:
            return {}
        placeholders = ",".join("?" for _ in turn_ids)
        rows = await self._engine.fetch_all(
            "SELECT turn_id, keyword FROM memory_keywords "
            "WHERE turn_id IN (" + placeholders + ")",
            tuple(turn_ids),
        )
        result: dict[int, list[str]] = {tid: [] for tid in turn_ids}
        for row in rows:
            result[row["turn_id"]].append(row["keyword"])
        return result

    async def search_turns(
        self,
        query: str = "",
        *,
        chat_address: str = "",
        source: str = "",
        role: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Search turns across sessions for WebUI debugging."""
        conditions: list[str] = []
        params: list[Any] = []

        if query:
            pattern = _like_pattern(query)
            conditions.append(
                "("
                "content LIKE ? ESCAPE '\\' OR "
                "session_id LIKE ? ESCAPE '\\' OR "
                "source LIKE ? ESCAPE '\\' OR "
                "metadata_json LIKE ? ESCAPE '\\'"
                ")"
            )
            params.extend([pattern, pattern, pattern, pattern])
        if chat_address:
            conditions.append("(session_id = ? OR session_id LIKE ? ESCAPE '\\')")
            params.extend([chat_address, _like_prefix(chat_address + ":")])
        if source:
            conditions.append("source = ?")
            params.append(source)
        if role:
            conditions.append("role = ?")
            params.append(role)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)
        rows = await self._engine.fetch_all(
            "SELECT id, session_id, role, content, source, metadata_json, created_at "
            f"FROM memory_turns {where_clause} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            tuple(params),
        )
        return [self._row_to_dict(row) for row in rows]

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
    ) -> list[dict[str, Any]]:
        """Read a chronological chat/session slice with an optional cursor."""
        conditions, params = self._turn_scope_conditions(
            chat_address=chat_address,
            session_id=session_id,
        )
        if query:
            pattern = _like_pattern(query)
            conditions.append(
                "(content LIKE ? ESCAPE '\\' OR metadata_json LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern])
        if since is not None:
            conditions.append("created_at >= ?")
            params.append(since.isoformat())
        if until is not None:
            conditions.append("created_at <= ?")
            params.append(until.isoformat())
        if before_turn_id is not None:
            conditions.append("id < ?")
            params.append(before_turn_id)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)
        rows = await self._engine.fetch_all(
            "SELECT id, session_id, role, content, source, metadata_json, created_at "
            f"FROM memory_turns {where_clause} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            tuple(params),
        )
        return [self._row_to_dict(row) for row in reversed(rows)]

    async def find_turn_by_message_id(
        self,
        message_id: str,
        *,
        chat_address: str = "",
        session_id: str = "",
    ) -> dict[str, Any] | None:
        """Find a platform message, preferring its confirmed outbound turn."""
        if not message_id:
            return None
        conditions, params = self._turn_scope_conditions(
            chat_address=chat_address,
            session_id=session_id,
        )
        conditions.append(
            "(json_extract(metadata_json, '$.message_id') = ? OR "
            "json_extract(metadata_json, '$.message_context.message_id') = ?)"
        )
        params.extend([message_id, message_id])
        row = await self._engine.fetch_one(
            "SELECT id, session_id, role, content, source, metadata_json, created_at "
            f"FROM memory_turns WHERE {' AND '.join(conditions)} "
            "ORDER BY (source = 'group_delivery') DESC, created_at DESC, id DESC LIMIT 1",
            tuple(params),
        )
        return self._row_to_dict(row) if row is not None else None

    async def read_turns_around(
        self,
        anchor_turn_id: int,
        *,
        chat_address: str = "",
        session_id: str = "",
        before: int = 5,
        after: int = 5,
    ) -> list[dict[str, Any]]:
        """Read neighboring turns around an anchor, in chronological order."""
        conditions, params = self._turn_scope_conditions(
            chat_address=chat_address,
            session_id=session_id,
        )
        scope_clause = f" AND {' AND '.join(conditions)}" if conditions else ""

        before_rows = await self._engine.fetch_all(
            "SELECT id, session_id, role, content, source, metadata_json, created_at "
            f"FROM memory_turns WHERE id < ?{scope_clause} "
            "ORDER BY id DESC LIMIT ?",
            (anchor_turn_id, *params, before),
        )
        anchor = await self._engine.fetch_one(
            "SELECT id, session_id, role, content, source, metadata_json, created_at "
            f"FROM memory_turns WHERE id = ?{scope_clause} LIMIT 1",
            (anchor_turn_id, *params),
        )
        after_rows = await self._engine.fetch_all(
            "SELECT id, session_id, role, content, source, metadata_json, created_at "
            f"FROM memory_turns WHERE id > ?{scope_clause} "
            "ORDER BY id ASC LIMIT ?",
            (anchor_turn_id, *params, after),
        )
        rows = [*reversed(before_rows)]
        if anchor is not None:
            rows.append(anchor)
        rows.extend(after_rows)
        return [self._row_to_dict(row) for row in rows]

    @staticmethod
    def _turn_scope_conditions(
        *,
        chat_address: str,
        session_id: str,
    ) -> tuple[list[str], list[Any]]:
        if session_id:
            return ["session_id = ?"], [session_id]
        if chat_address:
            # LIKE folds ASCII case even when the chat identifier is case-sensitive.
            prefix = chat_address + ":"
            return ["(session_id = ? OR substr(session_id, 1, length(?)) = ?)"], [
                chat_address,
                prefix,
                prefix,
            ]
        return [], []

    async def delete_turns_before(self, cutoff: datetime) -> int:
        """Delete turns older than cutoff. Returns count of deleted rows."""
        cutoff_iso = cutoff.isoformat()
        async with self._engine.write_transaction():
            # Delete keywords first (no ON DELETE CASCADE on the FK).
            await self._engine.execute(
                "DELETE FROM memory_keywords WHERE turn_id IN ("
                "SELECT id FROM memory_turns WHERE created_at < ?"
                ")",
                (cutoff_iso,),
            )
            cursor = await self._engine.execute(
                "DELETE FROM memory_turns WHERE created_at < ?",
                (cutoff_iso,),
            )
        return cursor.rowcount

    async def clear_session_turns(
        self, session_id: str, *, guard: Callable[[], None] | None = None
    ) -> int:
        """Delete all turns and keywords for a session. Returns deleted turn count."""
        async with self._engine.write_transaction(guard=guard):
            await self._engine.execute(
                "DELETE FROM memory_keywords WHERE turn_id IN ("
                "SELECT id FROM memory_turns WHERE session_id = ?"
                ")",
                (session_id,),
            )
            cursor = await self._engine.execute(
                "DELETE FROM memory_turns WHERE session_id = ?",
                (session_id,),
            )
            metadata = await self.get_session_metadata(session_id)
            if guard is not None:
                guard()
            metadata.pop("context_compaction", None)
            metadata["history_reset_at"] = _utc_now_iso()
            metadata.pop("memory_dream_retry_at", None)
            metadata.pop("memory_dream_error", None)
            await self._engine.execute(
                "UPDATE sessions SET metadata_json = ? WHERE session_id = ?",
                (json.dumps(metadata, ensure_ascii=False), session_id),
            )
        return cursor.rowcount

    async def list_sessions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """List sessions with turn counts."""
        rows = await self._engine.fetch_all(
            "SELECT s.session_id, s.workspace_id, s.created_at, "
            "s.last_active_at, s.metadata_json, "
            "(SELECT COUNT(*) FROM memory_turns t WHERE t.session_id = s.session_id) AS turn_count "
            "FROM sessions s ORDER BY s.last_active_at DESC LIMIT ?",
            (limit,),
        )
        results: list[dict[str, Any]] = []
        for row in rows:
            d: dict[str, Any] = dict(row)
            metadata_raw = d.pop("metadata_json", None)
            if isinstance(metadata_raw, str):
                try:
                    d["metadata"] = json.loads(metadata_raw)
                except (json.JSONDecodeError, ValueError):
                    d["metadata"] = {}
            else:
                d["metadata"] = {}
            results.append(d)
        return results

    async def list_sessions_pending_dream(
        self, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """List sessions that actually have turns beyond their dream cursor.

        Filters BEFORE applying LIMIT and orders fairly by oldest pending turn
        so older sessions are never starved by newly created empty sessions.
        """
        rows = await self._engine.fetch_all(
            "SELECT s.session_id, s.workspace_id, s.created_at, "
            "s.last_active_at, s.metadata_json, "
            "(SELECT COUNT(*) FROM memory_turns t WHERE t.session_id = s.session_id) AS turn_count, "
            "(SELECT MIN(t.created_at) FROM memory_turns t "
            " WHERE t.session_id = s.session_id "
            " AND t.id > COALESCE(CAST(json_extract(s.metadata_json, '$.memory_dream_last_turn_id') AS INTEGER), 0)"
            ") AS oldest_pending_at "
            "FROM sessions s "
            "WHERE EXISTS ("
            "  SELECT 1 FROM memory_turns t "
            "  WHERE t.session_id = s.session_id "
            "  AND t.id > COALESCE(CAST(json_extract(s.metadata_json, '$.memory_dream_last_turn_id') AS INTEGER), 0)"
            ") "
            "AND COALESCE(julianday(json_extract(s.metadata_json, '$.memory_dream_retry_at')), 0) <= julianday('now') "
            # Retry behind already waiting work, even when the scheduler's
            # interval exceeds backoff. Legacy errors have no retry timestamp.
            "ORDER BY CASE WHEN COALESCE(json_extract(s.metadata_json, '$.memory_dream_error'), '') <> '' "
            "THEN COALESCE(julianday(json_extract(s.metadata_json, '$.memory_dream_retry_at')), julianday('now')) "
            "ELSE julianday(oldest_pending_at) END, s.session_id ASC "
            "LIMIT ?",
            (limit,),
        )
        results: list[dict[str, Any]] = []
        for row in rows:
            d: dict[str, Any] = dict(row)
            d.pop("oldest_pending_at", None)
            metadata_raw = d.pop("metadata_json", None)
            if isinstance(metadata_raw, str):
                try:
                    d["metadata"] = json.loads(metadata_raw)
                except (json.JSONDecodeError, ValueError):
                    d["metadata"] = {}
            else:
                d["metadata"] = {}
            results.append(d)
        return results

    async def get_session_metadata(self, session_id: str) -> dict[str, Any]:
        """Get session metadata_json as a dict."""
        row = await self._engine.fetch_one(
            "SELECT metadata_json FROM sessions WHERE session_id = ?",
            (session_id,),
        )
        if row is None:
            return {}
        raw = row["metadata_json"]
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                return {}
        return {}

    async def update_session_metadata(
        self,
        session_id: str,
        updates: dict[str, Any],
        *,
        ensure: bool = False,
        guard: Callable[[], None] | None = None,
    ) -> None:
        """Merge updates into session metadata_json (upsert)."""
        async with self._session_write(guard):
            if ensure:
                await self._ensure_session(session_id)
            existing = await self.get_session_metadata(session_id)
            if guard is not None:
                guard()
            merged = {**existing, **updates}
            merged_json = json.dumps(merged, ensure_ascii=False)
            await self._engine.execute(
                "UPDATE sessions SET metadata_json = ? WHERE session_id = ?",
                (merged_json, session_id),
            )
            if guard is None:
                await self._engine.db.commit()

    async def set_error_notifications(self, session_id: str, mode: str) -> bool:
        """Patch one runtime field atomically, preserving concurrent session edits."""
        if mode not in {"interactive", "all", "none"}:
            raise ValueError("invalid error notification mode")
        return (
            await self.patch_runtime_settings(session_id, {"error_notifications": mode})
            is not None
        )

    async def patch_runtime_settings(
        self,
        session_id: str,
        updates: dict[str, Any],
        *,
        ensure: bool = False,
        guard: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        """Merge a runtime patch under the same lock as other metadata writes."""
        async with self._session_write(guard):
            if ensure:
                await self._ensure_session(session_id)
                if guard is not None:
                    guard()
            cursor = await self._engine.execute(
                "UPDATE sessions SET metadata_json = json_patch("
                "CASE WHEN json_valid(metadata_json) THEN metadata_json ELSE '{}' END, "
                "json_object('runtime', json(?))) "
                "WHERE session_id = ?",
                (json.dumps(updates, ensure_ascii=False), session_id),
            )
            if guard is None:
                await self._engine.db.commit()
            if not cursor.rowcount:
                return None
            meta = await self.get_session_metadata(session_id)
            runtime = meta.get("runtime")
            return runtime if isinstance(runtime, dict) else {}

    # -- Active session overrides --

    async def set_active_session(self, chat_key: str, session_id: str) -> None:
        """Persist the active session override for a chat."""
        now_iso = _utc_now_iso()
        async with self._engine.write_lock:
            await self._engine.execute(
                "INSERT INTO active_sessions (chat_key, session_id, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(chat_key) DO UPDATE SET "
                "session_id = excluded.session_id, updated_at = excluded.updated_at",
                (chat_key, session_id, now_iso),
            )
            await self._engine.db.commit()

    async def get_active_session(self, chat_key: str) -> str | None:
        """Return the persisted session override for a chat, or None."""
        row = await self._engine.fetch_one(
            "SELECT session_id FROM active_sessions WHERE chat_key = ?",
            (chat_key,),
        )
        if row is not None:
            return str(row["session_id"])
        return None

    async def load_all_active_sessions(self) -> dict[str, str]:
        """Return all persisted session overrides as {chat_key: session_id}."""
        rows = await self._engine.fetch_all(
            "SELECT chat_key, session_id FROM active_sessions"
        )
        return {str(row["chat_key"]): str(row["session_id"]) for row in rows}

    # -- Durable memory items --

    async def append_memory_item(
        self,
        *,
        item_id: str,
        scope_type: str,
        scope_id: str,
        kind: str,
        title: str,
        content: str,
        status: str,
        confidence: float,
        importance: float,
        sensitivity: str,
        sensitivity_source: str = "default",
        source: str,
        evidence: dict[str, Any] | None,
        metadata: dict[str, Any] | None,
        title_index: str,
        content_index: str,
        parent_id: str = "",
        root_id: str = "",
        node_type: str = "leaf",
        path: str = "",
        source_id: str = "",
        visibility: str = "shared",
        about_type: str = "unknown",
        about_id: str = "",
        origin_chat_id: str = "",
        trust_tier: str = "reported",
        pinned: bool = False,
    ) -> str:
        """Store a durable memory item and its FTS index row."""
        now_iso = _utc_now_iso()
        evidence_json = json.dumps(evidence, ensure_ascii=False) if evidence else None
        metadata_json = json.dumps(metadata, ensure_ascii=False) if metadata else None
        item = dict(
            item_id=item_id,
            scope_type=scope_type,
            scope_id=scope_id,
            kind=kind,
            title=title,
            content=content,
            status=status,
            confidence=confidence,
            importance=importance,
            sensitivity=sensitivity,
            sensitivity_source=sensitivity_source,
            source=source,
            evidence_json=evidence_json,
            metadata_json=metadata_json,
            created_at=now_iso,
            updated_at=now_iso,
            parent_id=parent_id,
            root_id=root_id,
            node_type=node_type,
            path=path,
            source_id=source_id,
            visibility=visibility,
            about_type=about_type,
            about_id=about_id,
            origin_chat_id=origin_chat_id,
            trust_tier=trust_tier,
            pinned=int(bool(pinned)),
            title_index=title_index,
            content_index=content_index,
        )
        async with self._engine.write_transaction():
            await self._insert_prepared_item(item)
        return item_id

    async def search_memory_items(
        self,
        fts_query: str,
        *,
        scope_type: str | None,
        scope_id: str | None,
        limit: int = 10,
        shared_account: bool = False,
    ) -> list[dict[str, Any]]:
        """Search durable items, optionally filtering scope type and/or id."""
        filters = ["memory_item_fts MATCH ?", "mi.status = 'active'"]
        params: list[Any] = [fts_query]
        if shared_account:
            filters.extend(
                [
                    "mi.sensitivity != 'secret_like'",
                    _PORTABLE_SQL_MI,
                ]
            )
        if scope_type is not None:
            filters.append("mi.scope_type = ?")
            params.append(scope_type)
        if scope_id is not None:
            filters.append("mi.scope_id = ?")
            params.append(scope_id)
        params.append(limit)
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS_MI}, bm25(memory_item_fts) AS score "
            "FROM memory_item_fts "
            "JOIN memory_items mi ON mi.item_id = memory_item_fts.item_id "
            f"WHERE {' AND '.join(filters)} "
            "ORDER BY score ASC, mi.importance DESC, mi.updated_at DESC "
            "LIMIT ?",
            tuple(params),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def list_memory_items(
        self,
        *,
        scope_type: str | None,
        scope_id: str | None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """List active durable items, optionally filtering type and/or id."""
        filters = ["status = 'active'"]
        params: list[Any] = []
        if scope_type is not None:
            filters.append("scope_type = ?")
            params.append(scope_type)
        if scope_id is not None:
            filters.append("scope_id = ?")
            params.append(scope_id)
        params.append(limit)
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS}, 0.0 AS score "
            "FROM memory_items "
            f"WHERE {' AND '.join(filters)} "
            "ORDER BY importance DESC, updated_at DESC LIMIT ?",
            tuple(params),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def list_memory_items_public_scoped(
        self,
        *,
        scope_type: str,
        scope_id: str,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        """List recent active PUBLIC items for a scope (Markdown projection)."""
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS}, 0.0 AS score "
            "FROM memory_items "
            "WHERE status = 'active' AND sensitivity = 'public' "
            "AND scope_type = ? AND scope_id = ? "
            "ORDER BY importance DESC, updated_at DESC LIMIT ?",
            (scope_type, scope_id, limit),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def search_memory_items_public_scoped(
        self,
        fts_query: str,
        *,
        scope_type: str,
        scope_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """FTS search active PUBLIC items within one exact scope."""
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS_MI}, bm25(memory_item_fts) AS score "
            "FROM memory_item_fts "
            "JOIN memory_items mi ON mi.item_id = memory_item_fts.item_id "
            "WHERE memory_item_fts MATCH ? AND mi.status = 'active' "
            "AND mi.sensitivity = 'public' "
            "AND mi.scope_type = ? AND mi.scope_id = ? "
            "ORDER BY score ASC, mi.importance DESC, mi.updated_at DESC LIMIT ?",
            (fts_query, scope_type, scope_id, limit),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def search_memory_items_public_all_scopes(
        self,
        fts_query: str,
        *,
        limit: int = 10,
        attributed_only: bool = False,
    ) -> list[dict[str, Any]]:
        """FTS5 search across all scopes for public, portable items."""
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS_MI}, bm25(memory_item_fts) AS score "
            "FROM memory_item_fts "
            "JOIN memory_items mi ON mi.item_id = memory_item_fts.item_id "
            "WHERE memory_item_fts MATCH ? "
            "AND mi.status = 'active' "
            "AND mi.sensitivity = 'public' "
            f"AND {_PORTABLE_SQL_MI} "
            "AND (? = 0 OR json_extract(mi.metadata_json, '$.attribution.subject.kind') IN ('bot','environment','account','person','chat','relationship')) "
            "ORDER BY score ASC, mi.importance DESC, mi.updated_at DESC "
            "LIMIT ?",
            (fts_query, int(attributed_only), limit),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def list_memory_items_public_all_scopes(
        self,
        *,
        limit: int = 100,
        attributed_only: bool = False,
    ) -> list[dict[str, Any]]:
        """List recent active public, portable items across all scopes."""
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS}, 0.0 AS score "
            "FROM memory_items "
            "WHERE status = 'active' AND sensitivity = 'public' "
            f"AND {_PORTABLE_SQL} "
            "AND (? = 0 OR json_extract(metadata_json, '$.attribution.subject.kind') IN ('bot','environment','account','person','chat','relationship')) "
            "ORDER BY importance DESC, updated_at DESC LIMIT ?",
            (int(attributed_only), limit),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def search_memory_items_for_viewer(
        self,
        fts_query: str,
        *,
        viewer: MemoryViewer,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """FTS5 search enforcing the single V3 4-value visibility predicate BEFORE LIMIT."""
        vis_sql, vis_params = build_visibility_sql(viewer, table_alias="mi")
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS_MI}, bm25(memory_item_fts) AS score "
            "FROM memory_item_fts "
            "JOIN memory_items mi ON mi.item_id = memory_item_fts.item_id "
            f"WHERE memory_item_fts MATCH ? AND mi.status = 'active' AND {vis_sql} "
            "ORDER BY score ASC, mi.importance DESC, mi.updated_at DESC "
            "LIMIT ?",
            (fts_query, *vis_params, limit),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def list_memory_items_for_viewer(
        self,
        *,
        viewer: MemoryViewer,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """List active items enforcing the V3 visibility predicate BEFORE LIMIT."""
        vis_sql, vis_params = build_visibility_sql(viewer)
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS}, 0.0 AS score "
            "FROM memory_items "
            f"WHERE status = 'active' AND {vis_sql} "
            "ORDER BY importance DESC, updated_at DESC LIMIT ?",
            (*vis_params, limit),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def search_memory_literal_for_viewer(
        self,
        query: str,
        *,
        viewer: MemoryViewer,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Literal substring fallback enforcing V3 visibility BEFORE LIMIT."""
        vis_sql, vis_params = build_visibility_sql(viewer)
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS}, 0.0 AS score "
            "FROM memory_items "
            f"WHERE status = 'active' AND {vis_sql} "
            "AND (instr(lower(content), lower(?)) > 0 OR instr(lower(title), lower(?)) > 0) "
            "ORDER BY importance DESC, updated_at DESC LIMIT ?",
            (*vis_params, query, query, limit),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def list_memory_embeddings_for_viewer(
        self,
        *,
        provider_id: str,
        model: str,
        dimensions: int,
        viewer: MemoryViewer,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """List embeddings for active items visible to *viewer* (filtered BEFORE LIMIT)."""
        vis_sql, vis_params = build_visibility_sql(viewer, table_alias="mi")
        rows = await self._engine.fetch_all(
            "SELECT me.embedding_id, me.item_id, me.provider_id, me.model, "
            "me.dimensions, me.content_hash, me.embedding_json, me.created_at "
            "FROM memory_embeddings me "
            "JOIN memory_items mi ON mi.item_id = me.item_id "
            f"WHERE mi.status = 'active' AND {vis_sql} "
            "AND me.provider_id = ? AND me.model = ? AND me.dimensions = ? "
            "AND me.content_hash = memory_embedding_hash(mi.title, mi.content) "
            "ORDER BY me.created_at DESC LIMIT ?",
            (*vis_params, provider_id, model, dimensions, limit),
        )
        return [self._memory_embedding_row_to_dict(row) for row in rows]

    async def select_working_profile_items(
        self,
        *,
        viewer: MemoryViewer,
        subject_pairs: list[tuple[str, str]],
        limit_addresses: int = 20,
        limit_pinned: int = 10,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Deterministically fetch (address_preferences, pinned_cards) for Working Profile."""
        vis_sql, vis_params = build_visibility_sql(viewer)
        person_pairs = [
            (kind, sid)
            for kind, sid in dict.fromkeys(subject_pairs)
            if kind in {"account", "person"} and sid
        ]

        address_rows: list[aiosqlite.Row] = []
        if person_pairs and limit_addresses > 0:
            subj_clauses: list[str] = []
            subj_params: list[Any] = []
            for kind, sid in person_pairs:
                subj_clauses.append("(about_type = ? AND about_id = ?)")
                subj_params.extend((kind, sid))
            address_rows = await self._engine.fetch_all(
                f"SELECT {_ITEM_COLS}, 0.0 AS score FROM memory_items "
                f"WHERE status = 'active' AND {vis_sql} "
                "AND (json_extract(metadata_json, '$.preference_key') = 'address' "
                "     OR json_extract(metadata_json, '$.relation') = 'alias') "
                f"AND ({' OR '.join(subj_clauses)}) "
                "ORDER BY CASE WHEN (visibility = 'chat_local' AND origin_chat_id = ?) "
                "                OR (scope_type = 'chat' AND scope_id = ?) THEN 0 ELSE 1 END ASC, "
                "updated_at DESC, item_id ASC LIMIT ?",
                (
                    *vis_params,
                    *subj_params,
                    viewer.chat_id,
                    viewer.chat_id,
                    min(limit_addresses, 50),
                ),
            )

        pinned_rows: list[aiosqlite.Row] = []
        if limit_pinned > 0:
            pin_clauses: list[str] = []
            pin_params: list[Any] = []
            for kind, sid in dict.fromkeys(subject_pairs):
                if not sid:
                    continue
                if kind in {"account", "person"}:
                    pin_clauses.append("(about_type = ? AND about_id = ?)")
                    pin_params.extend((kind, sid))
                    pin_clauses.append(
                        "(about_type = 'relationship' AND instr(',' || about_id || ',', ',' || ? || ',') > 0)"
                    )
                    pin_params.append(f"{kind}:{sid}")
                elif kind == "chat":
                    pin_clauses.append("(about_type = 'chat' AND about_id = ?)")
                    pin_params.append(sid)
            if viewer.chat_id:
                pin_clauses.append(
                    "(origin_chat_id = ? AND about_type IN ('chat', 'unknown'))"
                )
                pin_params.append(viewer.chat_id)
            if pin_clauses:
                pinned_rows = await self._engine.fetch_all(
                    f"SELECT {_ITEM_COLS}, 0.0 AS score FROM memory_items "
                    f"WHERE status = 'active' AND pinned = 1 AND {vis_sql} "
                    "AND COALESCE(json_extract(metadata_json, '$.preference_key'), '') != 'address' "
                    "AND COALESCE(json_extract(metadata_json, '$.relation'), '') != 'alias' "
                    f"AND ({' OR '.join(pin_clauses)}) "
                    "ORDER BY CASE WHEN origin_chat_id = ? THEN 0 ELSE 1 END ASC, "
                    "importance DESC, updated_at DESC, item_id ASC LIMIT ?",
                    (*vis_params, *pin_params, viewer.chat_id, min(limit_pinned, 50)),
                )

        return (
            [self._memory_item_row_to_dict(row) for row in address_rows],
            [self._memory_item_row_to_dict(row) for row in pinned_rows],
        )

    async def update_memory_item_pinned(self, item_id: str, pinned: bool) -> bool:
        """Toggle Working Profile pin state on an active memory item."""
        now_iso = _utc_now_iso()
        async with self._engine.write_lock:
            cursor = await self._engine.execute(
                "UPDATE memory_items SET pinned = ?, updated_at = ? "
                "WHERE item_id = ? AND status = 'active'",
                (int(bool(pinned)), now_iso, item_id),
            )
            await self._engine.db.commit()
        return cursor.rowcount > 0

    async def list_memory_items_all_scopes(
        self,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List recent active durable memory items across all scopes."""
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS}, 0.0 AS score "
            "FROM memory_items "
            "WHERE status = 'active' "
            "ORDER BY importance DESC, updated_at DESC LIMIT ?",
            (limit,),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def archive_memory_item(self, item_id: str) -> bool:
        """Mark a durable memory item as archived."""
        now_iso = _utc_now_iso()
        async with self._engine.write_lock:
            cursor = await self._engine.execute(
                "UPDATE memory_items SET status = 'archived', updated_at = ? "
                "WHERE item_id = ? AND status != 'archived'",
                (now_iso, item_id),
            )
            await self._engine.db.commit()
        return cursor.rowcount > 0

    async def get_memory_items_by_ids(
        self,
        item_ids: list[str],
    ) -> list[dict[str, Any]]:
        """Return active durable memory items by id."""
        if not item_ids:
            return []
        placeholders = ",".join("?" for _ in item_ids)
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS}, 0.0 AS score "
            f"FROM memory_items WHERE status = 'active' AND item_id IN ({placeholders})",
            tuple(item_ids),
        )
        by_id = {row["item_id"]: self._memory_item_row_to_dict(row) for row in rows}
        return [by_id[item_id] for item_id in item_ids if item_id in by_id]

    async def related_memory_items(self, item_ids: list[str]) -> list[dict[str, Any]]:
        if not item_ids:
            return []
        ids = list(dict.fromkeys(item_ids))[:20]
        slots = ",".join("?" for _ in ids)
        rows = await self._engine.fetch_all(
            "SELECT *, 0.0 AS score FROM memory_items WHERE status='active' AND ("
            f"json_extract(metadata_json,'$.replaces_item_id') IN ({slots}) OR "
            f"EXISTS (SELECT 1 FROM json_each(metadata_json,'$.related_item_ids') WHERE value IN ({slots})) OR "
            f"EXISTS (SELECT 1 FROM json_each(metadata_json,'$.conflicts_with_item_ids') WHERE value IN ({slots}))) "
            "ORDER BY created_at DESC, item_id LIMIT 100",
            tuple(ids * 3),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def get_memory_revision(self) -> int:
        row = await self._engine.fetch_one(
            "SELECT revision FROM memory_revision WHERE singleton=1"
        )
        return int(row["revision"]) if row else 0

    async def upsert_memory_embedding(
        self,
        *,
        embedding_id: str,
        item_id: str,
        provider_id: str,
        model: str,
        dimensions: int,
        content_hash: str,
        embedding: list[float],
        indexed: bool = False,
    ) -> str:
        """Insert or update a persisted memory embedding."""
        now_iso = _utc_now_iso()
        embedding_json = json.dumps(embedding, ensure_ascii=False)
        async with self._engine.write_lock:
            await self._engine.execute(
                "INSERT INTO memory_embeddings "
                "(embedding_id, item_id, provider_id, model, dimensions, "
                "content_hash, embedding_json, created_at, indexed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(item_id, provider_id, model, content_hash) "
                "DO UPDATE SET embedding_id = excluded.embedding_id, "
                "embedding_json = excluded.embedding_json, "
                "dimensions = excluded.dimensions, "
                "created_at = excluded.created_at, "
                "indexed = excluded.indexed",
                (
                    embedding_id,
                    item_id,
                    provider_id,
                    model,
                    dimensions,
                    content_hash,
                    embedding_json,
                    now_iso,
                    int(indexed),
                ),
            )
            await self._engine.db.commit()
        return embedding_id

    async def mark_memory_embeddings_indexed(self, embedding_ids: list[str]) -> None:
        """Mark persisted memory embeddings as synced to the active vector index."""
        if not embedding_ids:
            return
        placeholders = ",".join("?" for _ in embedding_ids)
        async with self._engine.write_lock:
            await self._engine.execute(
                f"UPDATE memory_embeddings SET indexed = 1 WHERE embedding_id IN ({placeholders})",
                tuple(embedding_ids),
            )
            await self._engine.db.commit()

    async def list_unindexed_memory_embeddings(
        self,
        *,
        provider_id: str,
        model: str,
        dimensions: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List active persisted embeddings not yet confirmed in the vector index."""
        filters = [
            "mi.status = 'active'",
            "me.provider_id = ?",
            "me.model = ?",
            "me.indexed = 0",
            "me.content_hash = memory_embedding_hash(mi.title, mi.content)",
        ]
        params: list[Any] = [provider_id, model]
        if dimensions > 0:
            filters.append("me.dimensions = ?")
            params.append(dimensions)
        params.append(limit)
        rows = await self._engine.fetch_all(
            "SELECT me.embedding_id, me.item_id, me.provider_id, me.model, "
            "me.dimensions, me.content_hash, me.embedding_json, me.created_at "
            "FROM memory_embeddings me "
            "JOIN memory_items mi ON mi.item_id = me.item_id "
            f"WHERE {' AND '.join(filters)} "
            "ORDER BY me.created_at ASC LIMIT ?",
            tuple(params),
        )
        return [self._memory_embedding_row_to_dict(row) for row in rows]

    async def filter_embedding_ids_for_model(
        self,
        embedding_ids: list[str],
        *,
        provider_id: str,
        model: str,
        dimensions: int,
    ) -> set[str]:
        """Return only embedding_ids that belong to the given vector space."""
        if not embedding_ids:
            return set()
        unique = list(dict.fromkeys(embedding_ids))
        placeholders = ",".join("?" for _ in unique)
        rows = await self._engine.fetch_all(
            "SELECT me.embedding_id FROM memory_embeddings me "
            "JOIN memory_items mi ON mi.item_id = me.item_id "
            f"WHERE me.embedding_id IN ({placeholders}) "
            "AND me.provider_id = ? AND me.model = ? AND me.dimensions = ? "
            "AND mi.status = 'active' AND me.content_hash = memory_embedding_hash(mi.title, mi.content)",
            (*unique, provider_id, model, dimensions),
        )
        return {str(row["embedding_id"]) for row in rows}

    async def list_memory_items_needing_embedding(
        self,
        *,
        provider_id: str,
        model: str,
        dimensions: int = 0,
        scope_type: str | None = None,
        scope_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List active items lacking an embedding for (provider, model, dimensions).

        Excludes already-embedded items at the SQL layer BEFORE LIMIT so lower
        importance items beyond the batch size are never starved.
        """
        filters = ["mi.status = 'active'"]
        params: list[Any] = []
        if scope_type is not None:
            filters.append("mi.scope_type = ?")
            params.append(scope_type)
        if scope_id is not None:
            filters.append("mi.scope_id = ?")
            params.append(scope_id)
        dim_clause = " AND me.dimensions = ?" if dimensions > 0 else ""
        filters.append(
            "NOT EXISTS ("
            "  SELECT 1 FROM memory_embeddings me "
            "  WHERE me.item_id = mi.item_id "
            "  AND me.provider_id = ? AND me.model = ?"
            f"{dim_clause}"
            "  AND me.content_hash = memory_embedding_hash(mi.title, mi.content)"
            ")"
        )
        params.extend((provider_id, model))
        if dimensions > 0:
            params.append(dimensions)
        params.append(limit)
        rows = await self._engine.fetch_all(
            f"SELECT {_ITEM_COLS_MI}, 0.0 AS score "
            "FROM memory_items mi "
            f"WHERE {' AND '.join(filters)} "
            "ORDER BY mi.importance DESC, mi.updated_at DESC, mi.item_id ASC LIMIT ?",
            tuple(params),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def list_memory_embeddings(
        self,
        *,
        provider_id: str,
        model: str,
        dimensions: int,
        scope_type: str,
        scope_id: str,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """List embeddings for active memory items in a scope."""
        rows = await self._engine.fetch_all(
            "SELECT me.embedding_id, me.item_id, me.provider_id, me.model, "
            "me.dimensions, me.content_hash, me.embedding_json, me.created_at "
            "FROM memory_embeddings me "
            "JOIN memory_items mi ON mi.item_id = me.item_id "
            "WHERE mi.status = 'active' "
            "AND mi.scope_type = ? AND mi.scope_id = ? "
            "AND me.provider_id = ? AND me.model = ? AND me.dimensions = ? "
            "AND me.content_hash = memory_embedding_hash(mi.title, mi.content) "
            "ORDER BY me.created_at DESC LIMIT ?",
            (scope_type, scope_id, provider_id, model, dimensions, limit),
        )
        return [self._memory_embedding_row_to_dict(row) for row in rows]

    async def list_memory_embedding_keys(
        self,
        *,
        provider_id: str,
        model: str,
        dimensions: int = 0,
    ) -> set[tuple[str, str]]:
        """Return persisted ``(item_id, content_hash)`` keys for a provider+model(+dim)."""
        if dimensions > 0:
            rows = await self._engine.fetch_all(
                "SELECT item_id, content_hash FROM memory_embeddings "
                "WHERE provider_id = ? AND model = ? AND dimensions = ?",
                (provider_id, model, dimensions),
            )
        else:
            rows = await self._engine.fetch_all(
                "SELECT item_id, content_hash FROM memory_embeddings "
                "WHERE provider_id = ? AND model = ?",
                (provider_id, model),
            )
        return {(str(row["item_id"]), str(row["content_hash"])) for row in rows}

    async def delete_memory_embeddings_for_item(self, item_id: str) -> int:
        """Delete persisted embeddings for one memory item."""
        async with self._engine.write_lock:
            cursor = await self._engine.execute(
                "DELETE FROM memory_embeddings WHERE item_id = ?",
                (item_id,),
            )
            await self._engine.db.commit()
        return cursor.rowcount

    # -- Memory consolidation candidates --

    async def append_memory_candidate(
        self,
        *,
        candidate_id: str,
        scope_type: str,
        scope_id: str,
        kind: str,
        title: str,
        content: str,
        status: str,
        confidence: float,
        evidence: dict[str, Any] | None,
        metadata: dict[str, Any] | None,
    ) -> str:
        """Store a consolidation candidate for audit/review."""
        now_iso = _utc_now_iso()
        evidence_json = json.dumps(evidence, ensure_ascii=False) if evidence else None
        metadata_json = json.dumps(metadata, ensure_ascii=False) if metadata else None
        async with self._engine.write_lock:
            await self._engine.execute(
                "INSERT INTO memory_candidates "
                "(candidate_id, scope_type, scope_id, kind, title, content, status, "
                "confidence, evidence_json, metadata_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    candidate_id,
                    scope_type,
                    scope_id,
                    kind,
                    title,
                    content,
                    status,
                    confidence,
                    evidence_json,
                    metadata_json,
                    now_iso,
                    now_iso,
                ),
            )
            await self._engine.db.commit()
        return candidate_id

    async def list_memory_candidates(
        self,
        *,
        status: str | None = None,
        scope_type: str | None = "global",
        scope_id: str | None = "__global__",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List candidates, optionally filtering scope type and/or id."""
        filters: list[str] = []
        params: list[Any] = []
        if scope_type is not None:
            filters.append("scope_type = ?")
            params.append(scope_type)
        if scope_id is not None:
            filters.append("scope_id = ?")
            params.append(scope_id)
        if status:
            filters.append("status = ?")
            params.append(status)
        params.append(limit)
        where_sql = f"WHERE {' AND '.join(filters)} " if filters else ""
        rows = await self._engine.fetch_all(
            "SELECT candidate_id, scope_type, scope_id, kind, title, content, "
            "status, confidence, evidence_json, metadata_json, created_at, "
            "updated_at FROM memory_candidates "
            f"{where_sql}"
            "ORDER BY updated_at DESC LIMIT ?",
            tuple(params),
        )
        return [self._memory_candidate_row_to_dict(row) for row in rows]

    async def get_memory_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        """Return a single consolidation candidate by ID."""
        row = await self._engine.fetch_one(
            "SELECT candidate_id, scope_type, scope_id, kind, title, content, "
            "status, confidence, evidence_json, metadata_json, created_at, "
            "updated_at FROM memory_candidates WHERE candidate_id = ?",
            (candidate_id,),
        )
        return self._memory_candidate_row_to_dict(row) if row is not None else None

    async def update_memory_candidate_status(
        self,
        candidate_id: str,
        status: str,
        *,
        expected_status: str | None = None,
    ) -> bool:
        """Update a consolidation candidate status, optionally guarding current status."""
        now_iso = _utc_now_iso()
        async with self._engine.write_lock:
            if expected_status is not None:
                cursor = await self._engine.execute(
                    "UPDATE memory_candidates SET status = ?, updated_at = ? "
                    "WHERE candidate_id = ? AND status = ?",
                    (status, now_iso, candidate_id, expected_status),
                )
            else:
                cursor = await self._engine.execute(
                    "UPDATE memory_candidates SET status = ?, updated_at = ? "
                    "WHERE candidate_id = ?",
                    (status, now_iso, candidate_id),
                )
            await self._engine.db.commit()
        return cursor.rowcount > 0

    async def _insert_keywords(self, turn_id: int, keywords: list[str]) -> None:
        """Insert keyword associations for a turn.

        TODO: This issues N individual INSERT statements. For CJK text jieba
        can produce 20-50+ keywords per turn. Replace with ``executemany`` or
        a single multi-value INSERT to reduce round-trips.
        """
        for keyword in keywords:
            await self._engine.execute(
                "INSERT INTO memory_keywords (turn_id, keyword) VALUES (?, ?)",
                (turn_id, keyword.lower()),
            )

    @staticmethod
    def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:  # type: ignore[name-defined]
        """Convert a database row to a plain dict with parsed metadata."""
        data: dict[str, Any] = dict(row)
        metadata_json = data.get("metadata_json")
        if isinstance(metadata_json, str):
            try:
                data["metadata"] = json.loads(metadata_json)
            except (json.JSONDecodeError, ValueError):
                data["metadata"] = None
        else:
            data["metadata"] = None
        data.pop("metadata_json", None)
        data.pop("match_count", None)
        return data

    @staticmethod
    def _memory_item_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
        """Convert a memory item row into a plain dict with parsed JSON fields."""
        data: dict[str, Any] = dict(row)
        evidence_raw = data.pop("evidence_json", None)
        metadata_raw = data.pop("metadata_json", None)
        if isinstance(evidence_raw, str):
            try:
                data["evidence"] = json.loads(evidence_raw)
            except (json.JSONDecodeError, ValueError):
                data["evidence"] = {}
        else:
            data["evidence"] = {}
        if isinstance(metadata_raw, str):
            try:
                data["metadata"] = json.loads(metadata_raw)
            except (json.JSONDecodeError, ValueError):
                data["metadata"] = {}
        else:
            data["metadata"] = {}
        return data

    @staticmethod
    def _memory_embedding_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
        """Convert a memory embedding row into a dict with parsed vector JSON."""
        data: dict[str, Any] = dict(row)
        embedding_raw = data.pop("embedding_json", None)
        if isinstance(embedding_raw, str):
            try:
                parsed = json.loads(embedding_raw)
            except (json.JSONDecodeError, ValueError):
                parsed = []
        else:
            parsed = []
        data["embedding"] = [
            float(value) for value in parsed if isinstance(value, int | float)
        ]
        return data

    @staticmethod
    def _memory_candidate_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
        """Convert a memory candidate row into a plain dict."""
        data: dict[str, Any] = dict(row)
        evidence_raw = data.pop("evidence_json", None)
        metadata_raw = data.pop("metadata_json", None)
        if isinstance(evidence_raw, str):
            try:
                data["evidence"] = json.loads(evidence_raw)
            except (json.JSONDecodeError, ValueError):
                data["evidence"] = {}
        else:
            data["evidence"] = {}
        if isinstance(metadata_raw, str):
            try:
                data["metadata"] = json.loads(metadata_raw)
            except (json.JSONDecodeError, ValueError):
                data["metadata"] = {}
        else:
            data["metadata"] = {}
        return data

    # ── Hierarchy (Phase 3b) ──────────────────────────────────

    async def get_memory_children(
        self,
        parent_id: str,
        *,
        scope_type: str | None = None,
        scope_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return direct children of a parent memory item."""
        sql = (
            "SELECT mi.*, 0.0 AS score FROM memory_items mi "
            "WHERE mi.parent_id = ? AND mi.status = 'active' "
        )
        params: list[Any] = [parent_id]
        if scope_type is not None:
            sql += "AND mi.scope_type = ? "
            params.append(scope_type)
        if scope_id is not None:
            sql += "AND mi.scope_id = ? "
            params.append(scope_id)
        sql += "ORDER BY mi.updated_at DESC LIMIT ?"
        params.append(max(1, limit))
        rows = await self._engine.fetch_all(sql, tuple(params))
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def get_memory_descendants(
        self,
        node_id: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return a node and all its descendants via recursive CTE."""
        rows = await self._engine.fetch_all(
            "WITH RECURSIVE subtree AS ("
            "  SELECT * FROM memory_items "
            "  WHERE item_id = ? AND status = 'active' "
            "  UNION ALL "
            "  SELECT mi.* FROM memory_items mi "
            "  JOIN subtree s ON mi.parent_id = s.item_id "
            "  WHERE mi.status = 'active' "
            ") "
            "SELECT *, 0.0 AS score FROM subtree "
            "ORDER BY updated_at DESC LIMIT ?",
            (node_id, max(1, limit)),
        )
        return [self._memory_item_row_to_dict(row) for row in rows]

    async def get_memory_parents(self, node_id: str) -> list[dict[str, Any]]:
        """Walk up the parent chain for a memory item."""
        result: list[dict[str, Any]] = []
        current_id = node_id
        for _ in range(20):
            row = await self._engine.fetch_one(
                "SELECT *, 0.0 AS score FROM memory_items "
                "WHERE item_id = ? AND status = 'active'",
                (current_id,),
            )
            if row is None:
                break
            d = self._memory_item_row_to_dict(row)
            result.append(d)
            parent = str(d.get("parent_id", "") or "")
            if not parent:
                break
            current_id = parent
        return result
