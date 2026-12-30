"""Structured memory lookup; apply visibility and subject filters before LIMIT."""

from __future__ import annotations

from typing import Any

from nahida_bot.agent.memory.visibility import MemoryViewer, build_visibility_sql
from nahida_bot.db.engine import DatabaseEngine


class SQLiteMemoryCatalog:
    def __init__(self, engine: DatabaseEngine) -> None:
        self._engine = engine

    async def select(
        self,
        *,
        scopes: list[tuple[str, str]] | None = None,
        category: str,
        subjects: list[tuple[str, str]],
        public_recall: bool = False,
        account_owner: str = "",
        chat_owner: str = "",
        query: str = "",
        limit: int = 5,
        preference_key: str = "",
        viewer: MemoryViewer | None = None,
    ) -> list[dict[str, Any]]:
        from nahida_bot.agent.memory.subjects import MEMORY_CATEGORIES
        from nahida_bot.db.repositories.sqlite_memory_repo import SQLiteMemoryRepository

        if category not in MEMORY_CATEGORIES or limit <= 0:
            return []
        if viewer is None and not scopes:
            return []

        params: list[Any] = []
        conditions: list[str] = ["status='active'"]

        if viewer is not None:
            vis_sql, vis_params = build_visibility_sql(viewer)
            conditions.append(vis_sql)
            params.extend(vis_params)
            effective_chat = viewer.chat_id or chat_owner
        else:
            effective_chat = chat_owner
            _portable_sql = (
                "COALESCE(lower(trim(CAST(json_extract(metadata_json,'$.portable') AS TEXT))), '1') "
                "NOT IN ('0', 'false', 'no', 'off')"
            )
            visibility: list[str] = []
            for scope_type, scope_id in scopes or []:
                clause = "(scope_type=? AND scope_id=?)"
                if scope_type == "global":
                    clause = "(scope_type=? AND scope_id=? AND sensitivity='public')"
                elif scope_type == "account" and scope_id != account_owner:
                    clause = f"(scope_type=? AND scope_id=? AND sensitivity!='secret_like' AND {_portable_sql})"
                visibility.append(clause)
                params.extend((scope_type, scope_id))
            if public_recall:
                visibility.append(f"(sensitivity='public' AND {_portable_sql})")
            conditions.append("(" + " OR ".join(visibility) + ")")
            conditions.append(
                "(sensitivity!='secret_like' OR (scope_type='chat' AND scope_id=?) "
                "OR (EXISTS (SELECT 1 FROM json_each(metadata_json,'$.attribution.evidence') e "
                "WHERE json_extract(e.value,'$.chat_id')=?) "
                "AND NOT EXISTS (SELECT 1 FROM json_each(metadata_json,'$.attribution.evidence') e "
                "WHERE COALESCE(json_extract(e.value,'$.chat_id'),'') NOT IN ('',?))))"
            )
            params.extend((chat_owner, chat_owner, chat_owner))

        kind = "json_extract(metadata_json, '$.attribution.subject.kind')"
        if category == "unknown":
            kind = f"COALESCE({kind},'unknown')"
        identity = "json_extract(metadata_json, '$.attribution.subject.id')"

        if preference_key == "address":
            conditions.append(
                "(json_extract(metadata_json,'$.preference_key')='address' "
                "OR json_extract(metadata_json,'$.relation')='alias')"
            )

        if category == "person":
            conditions.append(
                f"({kind} IN ('account','person') OR about_type IN ('account','person'))"
            )
        else:
            conditions.append(f"({kind}=? OR about_type=?)")
            params.extend((category, category))

        if category in {"person", "relationship", "chat"}:
            if not subjects:
                return []
            matches: list[str] = []
            for subject_kind, subject_id in dict.fromkeys(subjects):
                if category == "relationship":
                    matches.append(
                        "EXISTS (SELECT 1 FROM json_each(metadata_json, '$.attribution.subject.members') AS member "
                        "WHERE json_extract(member.value,'$.kind')=? AND json_extract(member.value,'$.id')=?)"
                    )
                    params.extend((subject_kind, subject_id))
                else:
                    matches.append(
                        f"(({kind}=? AND {identity}=?) OR (about_type=? AND about_id=?))"
                    )
                    params.extend((subject_kind, subject_id, subject_kind, subject_id))
            conditions.append("(" + " OR ".join(matches) + ")")

        if query:
            conditions.append(
                "(instr(lower(content),lower(?))>0 OR instr(lower(title),lower(?))>0)"
            )
            params.extend((query, query))

        order_clause = " ORDER BY importance DESC, updated_at DESC, item_id LIMIT ?"
        order_params: list[Any] = []
        if preference_key == "address":
            order_clause = (
                " ORDER BY CASE WHEN (visibility = 'chat_local' AND origin_chat_id = ?) "
                "                 OR (scope_type = 'chat' AND scope_id = ?) THEN 0 ELSE 1 END ASC, "
                "updated_at DESC, item_id LIMIT ?"
            )
            order_params.extend((effective_chat, effective_chat))
        elif preference_key:
            order_clause = " ORDER BY updated_at DESC, item_id LIMIT ?"

        rows = await self._engine.fetch_all(
            "SELECT *, 0.0 AS score FROM memory_items WHERE "
            + " AND ".join(conditions)
            + order_clause,
            (*params, *order_params, min(limit, 100)),
        )
        return [SQLiteMemoryRepository._memory_item_row_to_dict(row) for row in rows]
