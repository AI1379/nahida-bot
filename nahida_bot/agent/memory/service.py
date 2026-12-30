"""Unified conversation memory reads and validated writes.

Markdown is an explicit operator export. Model context and memory tools only
consume attributed records from this service; shared files are never fallback
sources. Storage, ranking and scheduling remain separate responsibilities.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, cast

import structlog

from nahida_bot.agent.memory.markdown import (
    MEMORY_FILE,
    MEMORY_SUMMARY_FILE,
    GENERATED_MEMORY_START,
    GENERATED_MEMORY_END,
    replace_generated_memory_section,
)
from nahida_bot.agent.memory.models import (
    MemoryCandidate,
    MemoryChanges,
    MemoryItem,
    MemoryRecord,
)
from nahida_bot.agent.memory.portability import (
    normalize_portable,
)
from nahida_bot.agent.memory.scope import (
    SCOPE_ID_GLOBAL,
    SCOPE_TYPE_GLOBAL,
)
from nahida_bot.agent.memory.store import StructuredMemoryStore
from nahida_bot.agent.memory.visibility import (
    MemoryViewer,
    item_visible_to_viewer,
)
from nahida_bot.agent.memory.write_policy import resolve_write_sensitivity

if TYPE_CHECKING:
    from nahida_bot.core.context import SessionContext
    from nahida_bot.identity.policy import MemoryWriteRequest
    from nahida_bot.agent.retrieval.models import RetrievalResult

logger = structlog.get_logger(__name__)

#: Default item budget when (re)projecting the workspace Markdown files.
DEFAULT_PROJECTION_LIMIT = 40


async def project_workspace_memory(
    store: StructuredMemoryStore,
    workspace_root: Path,
    *,
    scope_type: str = SCOPE_TYPE_GLOBAL,
    scope_id: str = SCOPE_ID_GLOBAL,
    limit: int = DEFAULT_PROJECTION_LIMIT,
) -> None:
    """Explicit operator export for one scope, never automatic model input.

    The export filters restricted items but may still contain context-bound
    public facts. It does not confer cross-chat applicability or permission.
    """
    try:
        items = await store.list_public_items(
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )
    except Exception as exc:  # pragma: no cover - defensive, store is local
        logger.warning("memory.projection_search_failed", error=str(exc))
        return

    # ``list_public_items`` already filters at the SQL layer (before the LIMIT,
    # so restricted items can't starve public ones out of the budget). This
    # Python filter is a defensive invariant guard at the leak boundary — a
    # no-op for the SQLite store, but fails closed if a backend ever forgets.
    public_items = [item for item in items if item.sensitivity == "public"]

    root = Path(workspace_root)
    root.mkdir(parents=True, exist_ok=True)
    from datetime import UTC, datetime
    from nahida_bot.agent.memory.rendering import format_memory_items

    export_header = f"Export scope: {scope_type}:{scope_id}\nExported at: {datetime.now(UTC).isoformat()}\n"
    body = format_memory_items(public_items[:limit], max_chars=1000000)
    summary = f"# Memory Summary\n\n{export_header}\n{body}\n"
    (root / MEMORY_SUMMARY_FILE).write_text(summary, encoding="utf-8")

    memory_file = root / MEMORY_FILE
    existing = memory_file.read_text(encoding="utf-8") if memory_file.exists() else ""
    generated = f"{GENERATED_MEMORY_START}\n## Structured Memory\n\n{export_header}\n{body}\n{GENERATED_MEMORY_END}"
    memory_file.write_text(
        replace_generated_memory_section(existing, generated),
        encoding="utf-8",
    )


class MemoryService:
    """Unified consumer-facing memory service over the durable store.

    Owns the read-cascade + soft-scope policy and the write policy so the agent
    (tools / plugin SDK / ``/memory`` command) and the gateway REST API share a
    single implementation. The store is the single writable source; this service
    mediates every consumer read/write and produces the filtered Markdown
    projection.
    """

    def __init__(
        self,
        store: StructuredMemoryStore,
        *,
        soft_scope: bool = False,
        projection_limit: int = DEFAULT_PROJECTION_LIMIT,
    ) -> None:
        self._store = store
        self._soft_scope = soft_scope
        self._projection_limit = projection_limit

    @property
    def store(self) -> StructuredMemoryStore:
        """The backing structured store (single source of truth)."""
        return self._store

    @property
    def soft_scope(self) -> bool:
        """Whether cross-scope public recall supplements the read cascade."""
        return self._soft_scope

    async def resolve_viewer(
        self,
        ctx: SessionContext | None,
        session_id: str = "",
        *,
        automatic: bool = False,
        allow_cross_chat_shared: bool | None = None,
    ) -> MemoryViewer:
        """Resolve the authenticated V3 ``MemoryViewer`` for one read or edit."""
        from nahida_bot.identity.policy import memory_read_request_from_context

        request = memory_read_request_from_context(ctx, session_id)
        is_private = request.target_type == "private"
        person_id = ""
        accounts: list[str] = []
        if is_private:
            if request.sender_account_key:
                accounts.append(request.sender_account_key)
            identity = getattr(self._store, "memory_identity", None)
            if request.person_id and request.sender_account_key and callable(identity):
                confirmed_person, confirmed_accounts = await cast(Any, identity)(
                    request.sender_account_key
                )
                person_id = str(confirmed_person or "")
                for key in confirmed_accounts:
                    if key and key not in accounts:
                        accounts.append(key)
            elif request.person_id and not request.sender_account_key:
                person_id = request.person_id
        return MemoryViewer(
            chat_id=request.chat_scope_id,
            is_private=is_private,
            person_id=person_id,
            account_keys=tuple(accounts),
            allow_cross_chat_shared=(
                self._soft_scope
                if allow_cross_chat_shared is None
                else allow_cross_chat_shared
            ),
            automatic=automatic,
        )

    async def retrieve(
        self,
        query: str,
        *,
        ctx: "SessionContext | None",
        session_id: str = "",
        limit: int = 5,
        embedding_provider: Any = None,
        vector_index: Any = None,
        fts_enabled: bool = True,
        vector_enabled: bool = False,
        hybrid_enabled: bool = True,
        automatic: bool = False,
    ) -> list[RetrievalResult]:
        """Resolve conversation visibility once, then delegate ranking to retrieval."""
        from dataclasses import replace

        from nahida_bot.agent.memory.assessment import rank_memory_versions
        from nahida_bot.agent.retrieval.adapters import (
            MemoryStoreRetrievalAdapter,
            _memory_item_to_retrieval,
        )
        from nahida_bot.agent.retrieval.models import RetrievalRequest, RetrievalScope

        viewer = await self.resolve_viewer(ctx, session_id, automatic=automatic)
        scopes = await self.read_scopes(ctx, session_id)
        adapter = MemoryStoreRetrievalAdapter(
            memory_store=self._store,
            embedding_provider=embedding_provider,
            vector_index=vector_index,
            soft_scope=self._soft_scope,
            automatic=automatic,
            allow_empty_query=not automatic,
            account_owner=ctx.sender_account_key if ctx else "",
            chat_owner=viewer.chat_id,
            viewer=viewer,
        )
        results = await adapter.retrieve(
            RetrievalRequest(
                query=query,
                source_type="memory",
                limit=min(max(limit * 3, limit), 100),
                scopes=tuple(RetrievalScope(*scope) for scope in scopes),
                fts_enabled=fts_enabled,
                vector_enabled=vector_enabled,
                hybrid_enabled=hybrid_enabled,
            )
        )
        # One-hop visible successor enrichment: if a retrieved memory has a
        # newer active replacement visible to this viewer, pull it in before
        # version ranking even when the newer phrasing did not match the query.
        related_fn = getattr(self._store, "related_items", None)
        if results and callable(related_fn):
            score_by_id = {result.result_id: result.score for result in results}
            existing_ids = set(score_by_id)
            linked = await cast(Any, related_fn)(list(existing_ids)[:20])
            for candidate in linked:
                prev_id = candidate.metadata.get("replaces_item_id")
                if (
                    candidate.item_id in existing_ids
                    or candidate.status != "active"
                    or prev_id not in score_by_id
                    or not item_visible_to_viewer(candidate, viewer)
                ):
                    continue
                boosted_score = max(score_by_id[prev_id], 0.01) * 1.15
                wrapped = _memory_item_to_retrieval(
                    replace(candidate, score=boosted_score), mode="fts"
                )
                results.append(replace(wrapped, score=boosted_score))
                existing_ids.add(candidate.item_id)

        if ctx and ctx.sender_account_key:
            from nahida_bot.agent.memory.attribution import with_present_accounts

            matches: dict[tuple[str, str], list[str]] = {
                scope: [ctx.sender_account_key]
                for scope in scopes
                if scope[0] in {"account", "person"}
            }
            if viewer.person_id:
                matches[("person", viewer.person_id)] = [ctx.sender_account_key]
            for key in viewer.account_keys:
                matches[("account", key)] = [ctx.sender_account_key]
            matches[("account", ctx.sender_account_key)] = [ctx.sender_account_key]
            results = [
                replace(result, raw=with_present_accounts(result.raw, matches))
                if result.raw is not None
                else result
                for result in results
            ]

        return rank_memory_versions(results, limit)

    async def search_items_cascade(
        self,
        query: str,
        *,
        ctx: "SessionContext | None",
        session_id: str = "",
        limit: int = 5,
    ) -> list[MemoryItem]:
        """Explicit recall uses the same cascade as automatic context."""
        results = await self.retrieve(
            query, ctx=ctx, session_id=session_id, limit=limit
        )
        return [result.raw for result in results if result.raw is not None]

    async def read_scopes(
        self, ctx: SessionContext | None, session_id: str = ""
    ) -> list[tuple[str, str]]:
        from dataclasses import replace
        from nahida_bot.identity.policy import (
            memory_read_request_from_context,
            resolve_memory_read_scopes,
        )

        request = memory_read_request_from_context(ctx, session_id)
        accounts: list[str] = []
        identity = getattr(self._store, "memory_identity", None)
        if (
            request.target_type == "private"
            and request.person_id
            and request.sender_account_key
            and callable(identity)
        ):
            person_id, accounts = await cast(Any, identity)(request.sender_account_key)
            request = replace(request, person_id=person_id)
        scopes = resolve_memory_read_scopes(request)
        if accounts:
            own = ("account", request.sender_account_key)
            position = scopes.index(own) + 1
            scopes[position:position] = [
                ("account", key)
                for key in accounts
                if key != request.sender_account_key
            ]
        return scopes

    async def context_items(
        self,
        *,
        ctx: SessionContext,
        participants: list[str] | None = None,
        category: str = "",
        query: str = "",
        limit_per_category: int = 3,
        preference_key: str = "",
    ) -> dict[str, list[MemoryItem]]:
        """A bounded dossier of the present people/chat, not a global biography dump."""
        from nahida_bot.agent.memory.subjects import MEMORY_CATEGORIES

        catalog = getattr(self._store, "catalog_items", None)
        if (
            not callable(catalog)
            or not ctx.chat_address
            or not ctx.chat_address.is_typed
        ):
            return {}
        viewer = await self.resolve_viewer(ctx, ctx.session_id)
        scopes = await self.read_scopes(ctx, ctx.session_id)
        subjects = [
            ("account", key)
            for key in dict.fromkeys(
                participants if participants is not None else [ctx.sender_account_key]
            )
            if key
        ]
        identity = getattr(self._store, "memory_identity", None)
        matches = {subject: [subject[1]] for subject in subjects}
        if callable(identity):
            for _, account in list(subjects):
                person_id, accounts = await cast(Any, identity)(account)
                if person_id:
                    subjects.append(("person", person_id))
                    subjects.extend(("account", key) for key in accounts)
                    matches[("person", person_id)] = [account]
                    for key in accounts:
                        matches[("account", key)] = [account]
        subjects.append(("chat", ctx.chat_address.chat_key))
        categories = (
            [category] if category in MEMORY_CATEGORIES else MEMORY_CATEGORIES[:-1]
        )
        result = {}
        from nahida_bot.agent.memory.attribution import with_present_accounts

        for name in categories:
            result[name] = await cast(Any, catalog)(
                scopes=scopes,
                category=name,
                subjects=subjects,
                public_recall=self._soft_scope,
                query="" if preference_key == "address" else query,
                limit=limit_per_category,
                account_owner=ctx.sender_account_key,
                chat_owner=ctx.chat_address.chat_key,
                preference_key=preference_key,
                viewer=viewer,
            )
            result[name] = [
                with_present_accounts(item, matches) for item in result[name]
            ]
            if preference_key == "address":
                from nahida_bot.agent.memory.address_preferences import (
                    rank_address_preferences,
                )

                result[name] = rank_address_preferences(
                    result[name], ctx.chat_address.chat_key
                )
        return result

    async def load_working_profile(
        self,
        *,
        ctx: SessionContext | None,
        session_id: str = "",
        participants: list[str] | None = None,
        max_chars: int = 800,
        max_addresses: int = 6,
        max_pinned_items: int = 5,
    ) -> str:
        """Deterministically load a compact Working Profile card (常驻名片).

        Uses only indexed SQL lookups through the unified 4-value visibility
        predicate (no vector search, no FTS, no LLM calls). Returns ``""`` when
        no visible address preferences or pinned cards exist for present actors.
        """
        from nahida_bot.agent.memory.address_preferences import (
            rank_address_preferences,
        )
        from nahida_bot.agent.memory.attribution import (
            item_subject,
            with_present_accounts,
        )
        from nahida_bot.agent.memory.rendering import format_working_profile

        if max_chars <= 0 or (max_addresses <= 0 and max_pinned_items <= 0):
            return ""
        selector = getattr(self._store, "select_working_profile", None)
        if not callable(selector):
            return ""

        viewer = await self.resolve_viewer(ctx, session_id)
        present_accounts: list[str] = []
        if ctx and ctx.sender_account_key:
            present_accounts.append(ctx.sender_account_key)
        for account in participants or []:
            if account and account not in present_accounts:
                present_accounts.append(account)
        present_accounts = present_accounts[:12]

        if not viewer.chat_id and not present_accounts and not viewer.all_identity_ids:
            return ""

        subject_pairs: list[tuple[str, str]] = [
            ("account", key) for key in present_accounts
        ]
        matches: dict[tuple[str, str], list[str]] = {
            ("account", key): [key] for key in present_accounts
        }
        identity = getattr(self._store, "memory_identity", None)
        if callable(identity):
            for account in present_accounts:
                person_id, linked_accounts = await cast(Any, identity)(account)
                if person_id:
                    subject_pairs.append(("person", person_id))
                    matches[("person", person_id)] = [account]
                    for linked in linked_accounts:
                        subject_pairs.append(("account", linked))
                        matches[("account", linked)] = [account]
        if viewer.person_id and ("person", viewer.person_id) not in subject_pairs:
            subject_pairs.append(("person", viewer.person_id))
        for key in viewer.account_keys:
            if ("account", key) not in subject_pairs:
                subject_pairs.append(("account", key))
        if viewer.chat_id:
            subject_pairs.append(("chat", viewer.chat_id))

        addr_items, pinned_items = await cast(Any, selector)(
            viewer=viewer,
            subject_pairs=subject_pairs,
            limit_addresses=max(max_addresses * 3, 12) if max_addresses > 0 else 0,
            limit_pinned=max(max_pinned_items * 2, 10) if max_pinned_items > 0 else 0,
        )
        addr_items = [
            item for item in addr_items if item_visible_to_viewer(item, viewer)
        ]
        pinned_items = [
            item for item in pinned_items if item_visible_to_viewer(item, viewer)
        ]

        # Exclude items superseded by a visible active replacement.
        all_ids = list(
            dict.fromkeys(
                [item.item_id for item in addr_items]
                + [item.item_id for item in pinned_items]
            )
        )
        superseded_ids: set[str] = {
            str(item.metadata.get("replaces_item_id") or "")
            for item in [*addr_items, *pinned_items]
            if item.metadata.get("replaces_item_id")
        }
        related_fn = getattr(self._store, "related_items", None)
        if all_ids and callable(related_fn):
            related = await cast(Any, related_fn)(all_ids)
            for rel in related:
                prev_id = rel.metadata.get("replaces_item_id")
                if (
                    rel.status == "active"
                    and isinstance(prev_id, str)
                    and prev_id
                    and item_visible_to_viewer(rel, viewer)
                ):
                    superseded_ids.add(prev_id)

        active_addrs = [
            with_present_accounts(item, matches)
            for item in addr_items
            if item.item_id not in superseded_ids
        ]
        ranked_addrs = rank_address_preferences(active_addrs, viewer.chat_id)
        # Keep the single winning address preference per logical person/account.
        selected_addrs: list[MemoryItem] = []
        seen_addr_owners: set[str] = set()
        for item in ranked_addrs:
            correspondence = item.metadata.get("present_subject_accounts")
            if isinstance(correspondence, dict) and correspondence:
                present_list = next(iter(correspondence.values()), None)
                owner_key = (
                    str(present_list[0])
                    if isinstance(present_list, list) and present_list
                    else item_subject(item).label()
                )
            else:
                owner_key = item_subject(item).label()
            if owner_key in seen_addr_owners:
                continue
            seen_addr_owners.add(owner_key)
            selected_addrs.append(item)
            if len(selected_addrs) >= max_addresses:
                break

        selected_pinned: list[MemoryItem] = []
        seen_pin_ids: set[str] = set()
        for item in pinned_items:
            if item.item_id in superseded_ids or item.item_id in seen_pin_ids:
                continue
            seen_pin_ids.add(item.item_id)
            selected_pinned.append(with_present_accounts(item, matches))
            if len(selected_pinned) >= max_pinned_items:
                break

        return format_working_profile(
            selected_addrs,
            selected_pinned,
            max_chars=max_chars,
        )

    async def get_items_for_context(
        self,
        item_ids: list[str],
        *,
        ctx: SessionContext | None,
        include_related: bool = True,
    ) -> list[MemoryItem]:
        """Read explicit IDs and one link hop, applying unified visibility to every endpoint."""
        from nahida_bot.agent.memory.relations import annotate_visible_links, item_links

        ids = list(dict.fromkeys(item_ids))[:20]
        viewer = await self.resolve_viewer(ctx, ctx.session_id if ctx else "")
        primary = [
            item
            for item in await self._store.get_items_by_ids(ids)
            if item_visible_to_viewer(item, viewer)
        ]
        items = list(primary)
        if include_related and primary:
            forward = list(
                dict.fromkeys(
                    target
                    for item in primary
                    for targets in item_links(item.metadata).values()
                    for target in targets
                )
            )[:100]
            linked = await self._store.get_items_by_ids(forward)
            reverse = getattr(self._store, "related_items", None)
            if callable(reverse):
                linked.extend(
                    await cast(Any, reverse)([item.item_id for item in primary])
                )
            items.extend(
                [item for item in linked if item_visible_to_viewer(item, viewer)]
            )
        return annotate_visible_links(items)[:100]

    def _visible_item(
        self, item: MemoryItem, ctx: SessionContext | None, scopes: set[tuple[str, str]]
    ) -> bool:
        """Legacy helper kept for direct callers; delegates to V3 visibility rules."""
        chat_id = ctx.chat_address.chat_key if ctx and ctx.chat_address else ""
        is_private = (
            ctx.chat_address.target_type == "private"
            if ctx and ctx.chat_address
            else ":private:" in chat_id
        )
        person_id = next((sid for st, sid in scopes if st == "person"), "")
        accounts = tuple(sid for st, sid in scopes if st == "account")
        viewer = MemoryViewer(
            chat_id=chat_id,
            is_private=is_private,
            person_id=person_id,
            account_keys=accounts,
            allow_cross_chat_shared=self._soft_scope,
        )
        return item_visible_to_viewer(item, viewer)

    def prepare_item(
        self,
        key: str,
        content: str,
        *,
        ctx: "SessionContext | None" = None,
        session_id: str = "",
        metadata: dict[str, Any] | None = None,
        write_request: MemoryWriteRequest | None = None,
    ) -> MemoryItem:
        """Prepare a mutation through the shared, pure write policy."""
        from nahida_bot.agent.memory.write_policy import prepare_memory_item

        return prepare_memory_item(
            key,
            content,
            ctx=ctx,
            session_id=session_id,
            metadata=metadata,
            write_request=write_request,
        )

    async def store_item(
        self,
        key: str,
        content: str,
        *,
        ctx: "SessionContext | None" = None,
        session_id: str = "",
        metadata: dict[str, Any] | None = None,
        guard: Callable[[], None] | None = None,
    ) -> str:
        values = dict(metadata or {})
        evidence_ids = values.pop("evidence_turn_ids", None)
        subject_account = values.pop("subject_account_key", "")
        relationship_accounts = values.pop("relationship_accounts", None)
        # Public tool callers cite original turns; they cannot supply their own
        # provenance object. Internal consolidators use prepare_item directly.
        values.pop("attribution", None)
        if evidence_ids:
            from nahida_bot.agent.memory.attribution import attribution_for_candidate
            from nahida_bot.identity.policy import memory_read_request_from_context

            reader = getattr(self._store, "get_turns_by_ids", None)
            if not callable(reader):
                raise ValueError("evidence lookup is unavailable")
            records = await cast(Any, reader)(evidence_ids)
            chat = memory_read_request_from_context(ctx, session_id).chat_scope_id
            from nahida_bot.agent.memory.attribution import EvidenceRef

            if any(EvidenceRef.from_record(r).chat_id != chat for r in records):
                raise ValueError("memory evidence must belong to the current chat")
            from dataclasses import asdict
            from nahida_bot.agent.memory.subjects import tool_subject

            subject = asdict(
                tool_subject(
                    str(values.get("subject", "unknown")),
                    current_account=ctx.sender_account_key if ctx else "",
                    chat_key=chat,
                    account_key=subject_account,
                    relationship_accounts=relationship_accounts,
                )
            )
            values["attribution"] = attribution_for_candidate(
                {
                    "evidence_turn_ids": evidence_ids,
                    "subject": subject,
                },
                records,
            ).to_dict()
        elif (
            subject_account
            or relationship_accounts
            or values.get("subject") == "relationship"
        ):
            raise ValueError("third-party subjects require evidence_turn_ids")
        item = self.prepare_item(
            key, content, ctx=ctx, session_id=session_id, metadata=values
        )
        from nahida_bot.agent.memory.models import MemoryChanges

        changes = MemoryChanges(additions=[item])
        await self.apply_changes(changes, guard=guard)
        return changes.additions[0].item_id

    async def apply_changes(
        self, changes: MemoryChanges, *, guard: Callable[[], None] | None = None
    ) -> int:
        """Use an atomic backend when available, retaining external-store support."""
        if changes.archives:
            raise ValueError("Archiving durable memory requires an operator action")
        if guard is not None:
            guard()
            from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore

            if isinstance(self._store, SQLiteMemoryStore):
                return await self._store.apply_memory_changes(changes, guard=guard)
        apply = getattr(self._store, "apply_memory_changes", None)
        if callable(apply):
            return await cast(Any, apply)(changes)
        from dataclasses import asdict, replace

        applied = 0
        for index, item in enumerate(changes.additions):
            fields = asdict(item)
            for key in (
                "item_id",
                "status",
                "created_at",
                "updated_at",
                "score",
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
            ):
                fields.pop(key, None)
            assigned_id = await self._store.append_item(**fields)
            changes.additions[index] = replace(item, item_id=assigned_id)
            applied += 1
        for candidate in changes.candidates:
            fields = asdict(candidate)
            fields.pop("created_at", None)
            fields.pop("updated_at", None)
            await getattr(self._store, "append_candidate")(**fields)
        for item_id in changes.archives:
            applied += int(await self._store.archive_item(item_id))
        return applied

    async def archive_item(self, item_id: str) -> bool:
        """Archive (soft-delete) a durable memory item."""
        return await self._store.archive_item(item_id)

    async def set_item_pinned(self, item_id: str, pinned: bool) -> bool:
        """Toggle Working Profile pin state on an active durable memory item."""
        setter = getattr(self._store, "set_item_pinned", None)
        if not callable(setter):
            return False
        return bool(await cast(Any, setter)(item_id, bool(pinned)))

    async def approve_candidate(
        self,
        candidate_id: str,
        *,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Operator approval of a pending consolidation candidate.

        - If ``candidate.kind == 'archive'``, executes the operator-approved
          archive of ``candidate.evidence['item_id']``.
        - Otherwise promotes the candidate into ``memory_items`` with
          ``source='webui'`` (``trust_tier='operator'``).
        """
        getter = getattr(self._store, "get_candidate", None)
        apply = getattr(self._store, "apply_memory_changes", None)
        if not callable(getter) or not callable(apply):
            raise RuntimeError("memory store does not support candidate approval")
        candidate: MemoryCandidate | None = await cast(Any, getter)(candidate_id)
        if candidate is None:
            raise KeyError(f"Memory candidate not found: {candidate_id}")
        if candidate.status != "pending":
            raise ValueError(
                f"Candidate {candidate_id} cannot be approved (status={candidate.status})"
            )

        if candidate.kind == "dream_batch":
            raise ValueError("Dream batch diagnostics require manual review")

        if candidate.kind == "archive":
            target_id = str(candidate.evidence.get("item_id") or "").strip()
            if not target_id:
                raise ValueError("Archive candidate is missing target item_id")
            archived = await cast(Any, apply)(
                MemoryChanges(archives=[target_id]),
                approval_id=candidate_id,
            )
            return {
                "candidate_id": candidate_id,
                "status": "accepted",
                "action": "archived" if archived else "already_archived",
                "item_id": target_id,
            }

        patch = dict(overrides or {})
        base_meta = {
            k: v
            for k, v in candidate.metadata.items()
            if k not in {"rejection_reason", "batch_turn_ids"}
        }
        scope_type = str(patch.pop("scope_type", "") or candidate.scope_type).strip()
        scope_id = str(patch.pop("scope_id", "") or candidate.scope_id).strip()
        title = str(patch.pop("title", "") or candidate.title or candidate.kind).strip()
        content = str(patch.pop("content", "") or candidate.content).strip()
        kind = str(patch.pop("kind", "") or candidate.kind).strip()

        merged_meta: dict[str, Any] = {
            **base_meta,
            **patch,
            "kind": kind,
            "scope_type": scope_type,
            "scope_id": scope_id,
            "source": "webui",
            "confidence": candidate.confidence,
            "evidence": {
                **candidate.evidence,
                "approved_candidate_id": candidate_id,
            },
            "approved_candidate_id": candidate_id,
        }
        from nahida_bot.identity.policy import MemoryWriteRequest

        write_request = MemoryWriteRequest(
            chat_scope_id=scope_id if scope_type == "chat" else "",
            person_id=scope_id if scope_type == "person" else None,
            sender_account_key=scope_id if scope_type == "account" else "",
        )
        item = self.prepare_item(
            title,
            content,
            metadata=merged_meta,
            write_request=write_request,
        )
        changes = MemoryChanges(additions=[item])
        await cast(Any, apply)(changes, approval_id=candidate_id)
        return {
            "candidate_id": candidate_id,
            "status": "accepted",
            "action": "created",
            "item_id": changes.additions[0].item_id,
        }

    async def reject_candidate(self, candidate_id: str) -> dict[str, Any]:
        """Operator rejection of a pending consolidation candidate."""
        getter = getattr(self._store, "get_candidate", None)
        updater = getattr(self._store, "update_candidate_status", None)
        if not callable(getter) or not callable(updater):
            raise RuntimeError("memory store does not support candidate rejection")
        candidate: MemoryCandidate | None = await cast(Any, getter)(candidate_id)
        if candidate is None:
            raise KeyError(f"Memory candidate not found: {candidate_id}")
        if candidate.status != "pending":
            raise ValueError(
                f"Candidate {candidate_id} cannot be rejected (status={candidate.status})"
            )
        claimed = await cast(Any, updater)(
            candidate_id, "rejected", expected_status="pending"
        )
        if not claimed:
            raise ValueError(f"Candidate {candidate_id} is no longer pending")
        return {
            "candidate_id": candidate_id,
            "status": "rejected",
            "action": "rejected",
            "item_id": "",
        }

    async def archive_item_for_context(
        self,
        item_id: str,
        *,
        ctx: "SessionContext | None",
        session_id: str = "",
    ) -> bool:
        """Compatibility entry: conversation contexts cannot archive memory."""
        return False

    async def update_item_for_context(
        self,
        item_id: str,
        content: str,
        *,
        ctx: "SessionContext | None",
        session_id: str = "",
        key: str = "",
        metadata: dict[str, Any] | None = None,
        guard: Callable[[], None] | None = None,
    ) -> str | None:
        """Replace a visible item, preserving provenance.

        An update appends a new version linked to the still-readable old item.
        Only an operator may archive either version.

        When *metadata* contains ``audience``, scope is re-resolved: ``global``
        promotes a public item to the shared global scope; ``current``
        re-resolves to the current identity/chat. Without ``audience`` the
        original scope is kept for backward-compatible in-place edits.
        """
        old = await self._accessible_item(item_id, ctx=ctx, session_id=session_id)
        if old is None or not content.strip():
            return None
        from nahida_bot.agent.memory.attribution import item_subject

        owner = item_subject(old).id
        actor = ctx.actor_account_key if ctx else ""
        confirmed_accounts = [actor] if actor and owner == actor else []
        identity = getattr(self._store, "memory_identity", None)
        if (
            actor
            and ctx
            and ctx.person_id
            and not confirmed_accounts
            and callable(identity)
        ):
            actor_person, accounts = await cast(Any, identity)(actor)
            if actor_person == ctx.person_id and (
                owner == actor_person or owner in accounts
            ):
                confirmed_accounts = [actor]
        if (
            old.metadata.get("preference_key") == "address"
            or old.metadata.get("relation") == "alias"
        ):
            if not confirmed_accounts:
                return None

        from dataclasses import replace
        from nahida_bot.agent.memory.models import MemoryChanges
        from nahida_bot.agent.memory.attribution import MemoryAttribution, EvidenceRef

        updates = dict(metadata or {})
        # Edits preserve the factual subject. Changing the current speaker or
        # moving storage scope cannot silently reassign somebody else's fact.
        updates.pop("attribution", None)
        updates.pop("subject", None)
        changed_sensitivity = "sensitivity" in updates
        sensitivity, sensitivity_source = (
            resolve_write_sensitivity(updates)
            if changed_sensitivity
            else (old.sensitivity, old.sensitivity_source)
        )
        values = {
            **old.metadata,
            **updates,
            "kind": updates.get("kind", old.kind),
            "source": "memory_update",
            "sensitivity": sensitivity,
            "confidence": updates.get("confidence", old.confidence),
            "importance": updates.get("importance", old.importance),
            "pinned": updates.get("pinned", old.pinned),
            "evidence": {"previous_item_id": old.item_id},
            "replaces_item_id": old.item_id,
            "updated_via": "memory_update",
            "_subject_accounts": confirmed_accounts,
        }
        if (
            "visibility" not in updates
            and not changed_sensitivity
            and "portable" not in updates
            and "audience" not in updates
            and "address_scope" not in updates
        ):
            values["visibility"] = old.visibility
        target_type = str(values.pop("target_scope_type", "") or "")
        target_id = str(values.pop("target_scope_id", "") or "")
        if target_type and target_id:
            values.update(scope_type=target_type, scope_id=target_id)
        elif updates.get("audience") == "global":
            values.update(scope_type=SCOPE_TYPE_GLOBAL, scope_id=SCOPE_ID_GLOBAL)
        elif "audience" not in updates:
            values.update(scope_type=old.scope_type, scope_id=old.scope_id)
        attribution = MemoryAttribution.parse(old.metadata)
        values["attribution"] = MemoryAttribution(
            attribution.subject,
            (EvidenceRef.from_context(ctx),) if ctx is not None else (),
        ).to_dict()
        if values.get("audience") == "global" and (
            sensitivity != "public" or not normalize_portable(values.get("portable"))
        ):
            return None
        try:
            replacement = self.prepare_item(
                key.strip() or old.title,
                content,
                ctx=ctx,
                session_id=session_id,
                metadata=values,
            )
        except ValueError:
            return None
        replacement = replace(replacement, sensitivity_source=sensitivity_source)
        from nahida_bot.agent.memory.relations import can_supersede

        if not can_supersede(old, replacement, confirmed_accounts):
            linked = dict(replacement.metadata)
            linked.pop("replaces_item_id", None)
            linked["conflicts_with_item_ids"] = [old.item_id]
            replacement = replace(replacement, metadata=linked)
        changes = MemoryChanges(additions=[replacement])
        if callable(getattr(self._store, "apply_memory_changes", None)):
            applied = await self.apply_changes(changes, guard=guard)
            return replacement.item_id if applied >= 0 else None
        await self.apply_changes(changes, guard=guard)
        return changes.additions[0].item_id

    async def _accessible_item(
        self,
        item_id: str,
        *,
        ctx: "SessionContext | None",
        session_id: str,
    ) -> MemoryItem | None:
        if not item_id:
            return None
        items = await self._store.get_items_by_ids([item_id])
        if not items:
            return None
        item = items[0]
        # Mutations stay bounded to items visible within the current chat,
        # confirmed personal identity, or shared global scope — never an
        # unrelated chat's cross-recalled memory.
        viewer = await self.resolve_viewer(
            ctx, session_id, allow_cross_chat_shared=False
        )
        if not item_visible_to_viewer(item, viewer):
            return None
        return item

    async def list_items(
        self,
        *,
        query: str = "",
        scope_type: str | None = SCOPE_TYPE_GLOBAL,
        scope_id: str | None = SCOPE_ID_GLOBAL,
        limit: int = 50,
        category: str = "",
    ) -> list[MemoryItem]:
        """List or search durable items with optional scope filters.

        Unfiltered by sensitivity — this is the admin/webui surface, not the
        recall path; the webui is trusted to see restricted items in its own
        workspace. ``None`` independently matches every scope type or id.
        """
        if category:
            from nahida_bot.agent.memory.subjects import MEMORY_CATEGORIES

            if category not in MEMORY_CATEGORIES:
                raise ValueError("unknown memory category")
            reader = getattr(self._store, "list_category_items", None)
            return (
                await cast(Any, reader)(
                    query,
                    category=category,
                    scope_type=scope_type,
                    scope_id=scope_id,
                    limit=limit,
                )
                if callable(reader)
                else []
            )
        return await self._store.search_items(
            query,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )

    async def list_candidates(
        self,
        *,
        status: str | None = None,
        scope_type: str | None = SCOPE_TYPE_GLOBAL,
        scope_id: str | None = SCOPE_ID_GLOBAL,
        limit: int = 20,
    ) -> list[MemoryCandidate]:
        """List consolidation candidates (the dreaming audit ledger)."""
        return await self._store.list_candidates(
            status=status,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )

    async def search_turns(
        self,
        query: str = "",
        *,
        chat_address: str = "",
        source: str = "",
        role: str = "",
        limit: int = 100,
    ) -> list[MemoryRecord]:
        """Cross-session raw-turn search (admin/debug view)."""
        return await self._store.search_turns(
            query,
            chat_address=chat_address,
            source=source,
            role=role,
            limit=limit,
        )

    async def read_chat_turns(
        self,
        *,
        chat_address: str = "",
        session_id: str = "",
        query: str = "",
        since: Any | None = None,
        until: Any | None = None,
        before_turn_id: int | None = None,
        limit: int = 50,
    ) -> list[MemoryRecord]:
        reader = cast(
            Callable[..., Awaitable[list[MemoryRecord]]] | None,
            getattr(self._store, "read_chat_turns", None),
        )
        if not callable(reader):
            return []
        return await reader(
            chat_address=chat_address,
            session_id=session_id,
            query=query,
            since=since,
            until=until,
            before_turn_id=before_turn_id,
            limit=limit,
        )

    async def find_turn_by_message_id(
        self,
        message_id: str,
        *,
        chat_address: str = "",
        session_id: str = "",
    ) -> MemoryRecord | None:
        finder = cast(
            Callable[..., Awaitable[MemoryRecord | None]] | None,
            getattr(self._store, "find_turn_by_message_id", None),
        )
        if not callable(finder):
            return None
        return await finder(
            message_id,
            chat_address=chat_address,
            session_id=session_id,
        )

    async def read_turns_around(
        self,
        anchor_turn_id: int,
        *,
        chat_address: str = "",
        session_id: str = "",
        before: int = 5,
        after: int = 5,
    ) -> list[MemoryRecord]:
        reader = cast(
            Callable[..., Awaitable[list[MemoryRecord]]] | None,
            getattr(self._store, "read_turns_around", None),
        )
        if not callable(reader):
            return []
        return await reader(
            anchor_turn_id,
            chat_address=chat_address,
            session_id=session_id,
            before=before,
            after=after,
        )

    async def project_workspace_memory(
        self,
        workspace_root: Path,
        *,
        scope_type: str = SCOPE_TYPE_GLOBAL,
        scope_id: str = SCOPE_ID_GLOBAL,
    ) -> None:
        """Regenerate the filtered Markdown projection (see module function)."""
        await project_workspace_memory(
            self._store,
            workspace_root,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=self._projection_limit,
        )
