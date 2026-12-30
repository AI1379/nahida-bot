"""Retrieval adapters over the existing Memory and KB storage APIs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast
import structlog

from nahida_bot_sdk.chat_address import chat_key_from_session_id

from nahida_bot.agent.memory.portability import item_is_portable, normalize_portable
from nahida_bot.agent.memory.scope import (
    SCOPE_ID_GLOBAL,
    SCOPE_TYPE_CHAT,
    SCOPE_TYPE_GLOBAL,
)
from nahida_bot.agent.memory.store import resolve_public_search
from nahida_bot.agent.retrieval.models import (
    RetrievalMode,
    RetrievalProvenance,
    RetrievalRequest,
    RetrievalResult,
    RetrievalScope,
)
from nahida_bot.agent.storage.tokenization import build_fts_query

VectorReadyCallback = Callable[[], Awaitable[tuple[Any | None, Any | None]]]
logger = structlog.get_logger(__name__)


class _QueryEmbedding:
    """Share the query vector across scopes within one retrieval call."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.cache: dict[tuple[str, ...], Any] = {}

    async def embed_texts(self, texts: list[str]) -> Any:
        key = tuple(texts)
        if key not in self.cache:
            self.cache[key] = await self.provider.embed_texts(texts)
        return self.cache[key]


class DocumentStoreRetrievalAdapter:
    """Adapter from ``DocumentStore`` search methods to common retrieval results.

    Supports optional **neighbor expansion**: when enabled, the top
    ``expand_neighbors_top_k`` results each pull ±1 sibling chunks (same
    ``source_id``, adjacent ``chunk_index``) and append them with a lower score
    and ``neighbor_of`` provenance in metadata.
    """

    def __init__(
        self,
        *,
        collection_name: str,
        store: Any,
        ensure_vector_ready: VectorReadyCallback | None = None,
        logger: Any | None = None,
        vector_failure_event: str = "retrieval.kb_vector_search_failed",
        expand_neighbors: bool = False,
        expand_neighbors_top_k: int = 3,
    ) -> None:
        self._collection_name = collection_name
        self._store = store
        self._ensure_vector_ready = ensure_vector_ready
        self._logger = logger
        self._vector_failure_event = vector_failure_event
        self._expand_neighbors = expand_neighbors
        self._expand_neighbors_top_k = expand_neighbors_top_k

    async def retrieve(self, request: RetrievalRequest) -> list[RetrievalResult]:
        """Search the document store using FTS, vector, or hybrid mode."""
        query = request.query.strip()
        limit = max(0, int(request.limit))
        if not query or limit <= 0:
            return []

        fts_enabled = request.fts_enabled and bool(build_fts_query(query))
        vector_enabled = request.vector_enabled
        if not fts_enabled and not vector_enabled:
            return []

        mode = _select_mode(
            fts_enabled=fts_enabled,
            vector_enabled=vector_enabled,
            hybrid_enabled=request.hybrid_enabled,
        )
        results: list[Any]
        if mode in {"hybrid", "vector"}:
            provider, vector_index = await self._ready_vector_search()
            if provider is not None:
                try:
                    if mode == "hybrid":
                        results = await self._store.search_hybrid(
                            query,
                            provider,
                            limit=limit,
                            vector_index=vector_index,
                        )
                    else:
                        results = await self._store.search_vector(
                            query,
                            provider,
                            limit=limit,
                            vector_index=vector_index,
                        )
                    converted = _above_threshold(
                        [
                            _document_result_to_retrieval(
                                result,
                                collection_name=self._collection_name,
                                mode=mode,
                            )
                            for result in results
                        ],
                        request.min_score,
                    )
                    return await self._maybe_expand_neighbors(converted)
                except Exception as exc:
                    if self._logger is not None:
                        self._logger.warning(
                            self._vector_failure_event,
                            collection=self._collection_name,
                            mode=mode,
                            error=str(exc),
                            fallback="fts" if fts_enabled else "none",
                        )
            if not fts_enabled:
                return []

        results = await self._store.search(query, limit=limit)
        converted = _above_threshold(
            [
                _document_result_to_retrieval(
                    result,
                    collection_name=self._collection_name,
                    mode="fts",
                )
                for result in results
            ],
            request.min_score,
        )
        return await self._maybe_expand_neighbors(converted)

    async def _maybe_expand_neighbors(
        self, results: list[RetrievalResult]
    ) -> list[RetrievalResult]:
        """Optionally expand the top results with adjacent sibling chunks."""
        if not self._expand_neighbors or not results:
            return results
        get_neighbors = getattr(self._store, "get_neighbors", None)
        if not callable(get_neighbors):
            return results
        get_neighbors = cast(Any, get_neighbors)

        expanded: list[RetrievalResult] = []
        seen: set[str] = {r.result_id for r in results}
        top_k = max(0, self._expand_neighbors_top_k)
        for rank, result in enumerate(results):
            expanded.append(result)
            if rank >= top_k:
                continue
            source_id = _source_id_from_result(result)
            chunk_index = _chunk_index_from_result(result)
            if not source_id:
                continue
            try:
                neighbors = await get_neighbors(
                    source_id,
                    chunk_index=chunk_index,
                    before=1,
                    after=1,
                )
            except Exception:
                continue
            for neighbor_raw in neighbors or []:
                n_doc_id = str(getattr(neighbor_raw, "doc_id", ""))
                if n_doc_id in seen or n_doc_id == result.result_id:
                    continue
                seen.add(n_doc_id)
                n_result = _document_result_to_retrieval(
                    neighbor_raw,
                    collection_name=self._collection_name,
                    mode=result.mode,
                )
                expanded.append(
                    RetrievalResult(
                        result_id=n_result.result_id,
                        title=n_result.title,
                        text=n_result.text,
                        source_type=n_result.source_type,
                        score=n_result.score * 0.8,
                        mode=n_result.mode,
                        provenance=n_result.provenance,
                        metadata={
                            **n_result.metadata,
                            "neighbor_of": result.result_id,
                        },
                        raw=n_result.raw,
                    )
                )
        return expanded

    async def _ready_vector_search(self) -> tuple[Any | None, Any | None]:
        if self._ensure_vector_ready is None:
            return None, None
        return await self._ensure_vector_ready()


class MemoryStoreRetrievalAdapter:
    """Adapter from durable memory item search to common retrieval results."""

    def __init__(
        self,
        *,
        memory_store: Any,
        embedding_provider: Any | None = None,
        vector_index: Any | None = None,
        soft_scope: bool = False,
        automatic: bool = False,
        allow_empty_query: bool = False,
        account_owner: str = "",
        chat_owner: str = "",
        viewer: Any | None = None,
    ) -> None:
        self._memory_store = memory_store
        self._embedding_provider = embedding_provider
        self._vector_index = vector_index
        self._soft_scope = soft_scope
        self._automatic = automatic
        self._allow_empty_query = allow_empty_query
        self._account_owner = account_owner
        self._chat_owner = chat_owner
        self._viewer = viewer

    async def retrieve(self, request: RetrievalRequest) -> list[RetrievalResult]:
        """Search memory, cascading across the request's scopes in priority order.

        ``request.scopes`` (an ordered tuple) drives an N-level cascade: each
        scope is searched with the remaining result budget and deduped against
        earlier scopes by ``result_id``. When ``scopes`` is empty, the legacy
        ``scope`` / ``allow_global_fallback`` pair is used (chat -> global),
        preserving V1 behavior exactly. The identity-aware read cascade
        (person -> account -> chat -> global) is built by the caller and passed
        here as ``scopes``; see ``nahida_bot.identity.policy``.
        """
        query = request.query.strip()
        limit = max(0, int(request.limit))
        if (not query and not self._allow_empty_query) or limit <= 0:
            return []

        fts_enabled = request.fts_enabled
        vector_enabled = request.vector_enabled and self._embedding_provider is not None
        if not fts_enabled and not vector_enabled:
            return []

        mode = _select_mode(
            fts_enabled=fts_enabled,
            vector_enabled=vector_enabled,
            hybrid_enabled=request.hybrid_enabled,
        )
        if self._viewer is not None and callable(
            getattr(self._memory_store, "search_items_for_viewer", None)
        ):
            return await self._search_for_viewer(
                query,
                limit,
                mode,
                request.min_score,
            )
        return await self._cascade(
            self._effective_scopes(request),
            query,
            limit,
            mode,
            request.min_score,
            soft_scope=self._soft_scope,
        )

    async def _search_for_viewer(
        self,
        query: str,
        limit: int,
        mode: RetrievalMode,
        min_score: float,
    ) -> list[RetrievalResult]:
        """Single V3 SQL visibility search (FTS + optional vector), ranked cleanly."""
        from nahida_bot.agent.memory.visibility import item_visible_to_viewer
        from nahida_bot.agent.retrieval.memory_ranking import MemoryCandidatePool

        viewer = self._viewer
        if viewer is None:
            return []
        fetch = min(max(limit * 4, 20), 100)
        modes: tuple[RetrievalMode, ...] = (
            ("fts", "vector")
            if mode == "hybrid" and query
            else (mode if query else "fts",)
        )
        candidates = MemoryCandidatePool(min_score)
        provider = (
            _QueryEmbedding(self._embedding_provider)
            if self._embedding_provider is not None
            else None
        )
        for search_mode in modes:
            if search_mode == "vector":
                vec_fn = getattr(
                    self._memory_store, "search_items_vector_for_viewer", None
                )
                if not callable(vec_fn) or provider is None:
                    continue
                try:
                    items = await cast(Any, vec_fn)(
                        query,
                        provider,
                        viewer=viewer,
                        limit=fetch,
                        vector_index=self._vector_index,
                    )
                except Exception as exc:
                    if "fts" not in modes:
                        raise
                    logger.warning(
                        "memory.vector_lookup_failed", error_type=type(exc).__name__
                    )
                    continue
                candidates.add(
                    [
                        _memory_item_to_retrieval(item, mode="vector")
                        for item in items
                        if item_visible_to_viewer(item, viewer)
                    ]
                )
            else:
                fts_fn = getattr(self._memory_store, "search_items_for_viewer")
                items = await fts_fn(query, viewer=viewer, limit=fetch)
                candidates.add(
                    [
                        _memory_item_to_retrieval(item, mode="fts")
                        for item in items
                        if item_visible_to_viewer(item, viewer)
                    ]
                )
        return candidates.rank(query=query, limit=limit)

    @staticmethod
    def _effective_scopes(request: RetrievalRequest) -> list[RetrievalScope]:
        """Resolve the ordered scope list for a request.

        An explicit ``scopes`` tuple wins. Otherwise the legacy single ``scope``
        is used, expanded to ``[scope, global]`` when ``allow_global_fallback``
        is set on a chat scope. A missing scope defaults to global.
        """
        if request.scopes:
            return list(request.scopes)
        scope = request.scope or RetrievalScope(SCOPE_TYPE_GLOBAL, SCOPE_ID_GLOBAL)
        if scope.scope_type == SCOPE_TYPE_CHAT and request.allow_global_fallback:
            return [scope, RetrievalScope(SCOPE_TYPE_GLOBAL, SCOPE_ID_GLOBAL)]
        return [scope]

    async def _cascade(
        self,
        scopes: list[RetrievalScope],
        query: str,
        limit: int,
        mode: RetrievalMode,
        min_score: float,
        *,
        soft_scope: bool = False,
    ) -> list[RetrievalResult]:
        """Collect authorized candidates first; rank across scopes and evidence quality."""
        from nahida_bot.agent.memory.attribution import allows_automatic_cross_recall
        from nahida_bot.agent.retrieval.memory_ranking import MemoryCandidatePool

        fetch = min(max(limit * 4, 20), 100)
        modes: tuple[RetrievalMode, ...] = (
            ("fts", "vector")
            if mode == "hybrid" and query
            else (mode if query else "fts",)
        )
        candidates = MemoryCandidatePool(min_score)
        provider = (
            _QueryEmbedding(self._embedding_provider)
            if self._embedding_provider is not None
            else None
        )

        vector_failed = False
        for scope in scopes:
            for search_mode in modes:
                if search_mode == "vector" and vector_failed:
                    continue
                try:
                    hits = await self._search_scope(
                        scope,
                        query,
                        fetch,
                        mode=search_mode,
                        embedding_provider=provider,
                    )
                except Exception as exc:
                    if search_mode != "vector" or "fts" not in modes:
                        raise
                    vector_failed = True
                    logger.warning(
                        "memory.vector_lookup_failed", error_type=type(exc).__name__
                    )
                    continue
                candidates.add(hits)
        if soft_scope:
            public = await self._search_public_all_scopes(query, fetch)
            candidates.add(
                [
                    item
                    for item in public
                    if item_is_portable(item.raw)
                    and (
                        not self._automatic
                        or (
                            item.raw is not None
                            and allows_automatic_cross_recall(item.raw)
                        )
                    )
                ]
            )

        return candidates.rank(query=query, limit=limit)

    async def _search_public_all_scopes(
        self,
        query: str,
        limit: int,
    ) -> list[RetrievalResult]:
        """Soft-scope pass: public portable items across all scopes.

        The SQLite store enforces ``sensitivity='public'`` and
        ``metadata.portable != false`` before LIMIT. Results are reported as
        FTS-mode regardless of the primary cascade mode, because this round is
        FTS-sourced even when the in-scope cascade ran vector/hybrid.
        """
        search_public = getattr(
            self._memory_store, "search_items_public_all_scopes", None
        )
        if self._automatic:
            attributed_search = getattr(
                self._memory_store, "search_items_public_attributed_all_scopes", None
            )
            if callable(attributed_search):
                search_public = attributed_search
        if not callable(search_public):
            return []
        search_public = cast(Any, search_public)
        items = await search_public(query, limit=limit)
        return [_memory_item_to_retrieval(item, mode="fts") for item in list(items)]

    async def _search_scope(
        self,
        scope: RetrievalScope,
        query: str,
        limit: int,
        *,
        mode: RetrievalMode,
        embedding_provider: Any = None,
    ) -> list[RetrievalResult]:
        if (
            self._account_owner
            and scope.scope_type == "account"
            and scope.scope_id != self._account_owner
        ):
            search_shared = getattr(
                self._memory_store, "search_items_shared_account", None
            )
            if not callable(search_shared):
                return []
            items = await cast(Any, search_shared)(
                query, account_key=scope.scope_id, limit=limit
            )
            return [
                _memory_item_to_retrieval(item, mode="fts")
                for item in items
                if item.sensitivity != "secret_like"
                and normalize_portable(item.metadata.get("portable"), default=True)
            ]
        if mode == "hybrid":
            search_items = getattr(self._memory_store, "search_items_hybrid", None)
            if not callable(search_items):
                return await self._search_scope(scope, query, limit, mode="fts")
            search_items = cast(Any, search_items)
            items = await search_items(
                query,
                embedding_provider or self._embedding_provider,
                scope_type=scope.scope_type,
                scope_id=scope.scope_id,
                limit=limit,
                vector_index=self._vector_index,
            )
        elif mode == "vector":
            search_items = getattr(self._memory_store, "search_items_vector", None)
            if not callable(search_items):
                return []
            search_items = cast(Any, search_items)
            items = await search_items(
                query,
                embedding_provider or self._embedding_provider,
                scope_type=scope.scope_type,
                scope_id=scope.scope_id,
                limit=limit,
                vector_index=self._vector_index,
            )
        else:
            search_items = resolve_public_search(
                self._memory_store,
                public_only=scope.scope_type == SCOPE_TYPE_GLOBAL,
            )
            if search_items is None:
                return []
            items = await search_items(
                query,
                scope_type=scope.scope_type,
                scope_id=scope.scope_id,
                limit=limit,
            )
        if scope.scope_type == SCOPE_TYPE_GLOBAL:
            # Vector/hybrid backends do not yet have a sensitivity predicate at
            # the index layer. Fail closed after hydration so legacy restricted
            # global rows can never enter an ordinary chat's global fallback.
            items = [
                item
                for item in items
                if str(getattr(item, "sensitivity", "public")) == "public"
            ]
        if self._chat_owner:
            from nahida_bot.agent.memory.attribution import secret_visible_in_chat

            items = [
                item for item in items if secret_visible_in_chat(item, self._chat_owner)
            ]
        return [_memory_item_to_retrieval(item, mode=mode) for item in list(items)]


class ConversationTurnsRetrievalAdapter:
    """Adapter from cross-session raw-turn search to common retrieval results.

    Wraps the structured memory store's ``search_turns`` — the same raw-turn
    base that ``search_chat_history`` reads — as the ``conversation_turns``
    third retrieval source (A1, memory-architecture-exploration §8 Step 2).
    Results carry chat-scope provenance so prompt-side consumers can tell a
    soft-recalled turn from another conversation apart from in-scope context.

    Raw turns have no relevance scorer (the store orders by recency) and no
    sensitivity tag (they are soft-gated by policy, not filtered here); the
    ``score`` is 0.0 and consumers should rely on fused rank order.
    """

    def __init__(self, *, memory_store: Any) -> None:
        self._memory_store = memory_store

    async def retrieve(self, request: RetrievalRequest) -> list[RetrievalResult]:
        """Search raw turns across sessions, newest first.

        Multiple chat scopes are treated as an OR filter (chat-domain
        narrowing): each scope is searched separately and the per-scope
        newest-first lists are interleaved round-robin, so no timestamp
        comparison across records is needed.
        """
        query = request.query.strip()
        limit = max(0, int(request.limit))
        if not query or limit <= 0:
            return []
        search_turns = getattr(self._memory_store, "search_turns", None)
        if not callable(search_turns):
            return []
        search_turns = cast(Any, search_turns)
        chat_filters = self._chat_filters(request)
        if not chat_filters:
            records = list(await search_turns(query, chat_address="", limit=limit))
        elif len(chat_filters) == 1:
            records = list(
                await search_turns(query, chat_address=chat_filters[0], limit=limit)
            )
        else:
            buckets = [
                list(await search_turns(query, chat_address=chat, limit=limit))
                for chat in chat_filters
            ]
            records = []
            for rank in range(limit):
                for bucket in buckets:
                    if rank < len(bucket):
                        records.append(bucket[rank])
                if len(records) >= limit:
                    break
            records = records[:limit]
        return [_turn_record_to_retrieval(record) for record in records]

    @staticmethod
    def _chat_filters(request: RetrievalRequest) -> list[str]:
        """Resolve chat filters from the request's chat scopes (OR semantics)."""
        scopes = request.scopes or ((request.scope,) if request.scope else ())
        filters = [
            scope.scope_id
            for scope in scopes
            if scope.scope_type == SCOPE_TYPE_CHAT and scope.scope_id
        ]
        # Dedupe while preserving order.
        return list(dict.fromkeys(filters))


def _turn_record_to_retrieval(record: Any) -> RetrievalResult:
    """Convert one ``MemoryRecord`` row into a retrieval result."""
    turn = getattr(record, "turn", None)
    turn_id = str(getattr(record, "turn_id", "") or "")
    session_id = str(getattr(record, "session_id", "") or "")
    role = str(getattr(turn, "role", "") or "") if turn is not None else ""
    source = str(getattr(turn, "source", "") or "") if turn is not None else ""
    content = str(getattr(turn, "content", "") or "") if turn is not None else ""
    created_at = getattr(turn, "created_at", None) if turn is not None else None
    created_str = (
        cast(Any, created_at).isoformat()
        if created_at is not None and hasattr(created_at, "isoformat")
        else ""
    )
    chat_key = chat_key_from_session_id(session_id)
    return RetrievalResult(
        result_id=f"turn-{turn_id}" if turn_id else f"turn@{session_id}",
        title=f"[{role or 'turn'}] {chat_key or session_id}",
        text=content,
        source_type="conversation_turns",
        score=0.0,
        mode="fts",
        provenance=RetrievalProvenance(
            source_type="conversation_turns",
            source_id=turn_id,
            scope_type=SCOPE_TYPE_CHAT,
            scope_id=chat_key,
            metadata={"session_id": session_id, "role": role},
        ),
        metadata={
            "session_id": session_id,
            "message_context": _dict_metadata(getattr(turn, "metadata", None)).get(
                "message_context", {}
            ),
            "chat_key": chat_key,
            "role": role,
            "turn_source": source,
            "created_at": created_str,
            "raw_turn": True,
        },
        raw=record,
    )


def _above_threshold(
    items: list[RetrievalResult],
    min_score: float,
) -> list[RetrievalResult]:
    """Drop results below ``min_score``.

    ``min_score`` is compared against each result's score; results below the
    threshold are dropped.  The sentinel value ``float('-inf')`` (the default)
    means "no filtering", preserving the raw top-k ordering.  Filtering happens
    per scope in the memory cascade so a weak chat-scoped hit does not consume
    budget that the global fallback could fill with a stronger match.
    """
    if min_score == float("-inf"):
        return items
    return [item for item in items if item.score >= min_score]


def _select_mode(
    *,
    fts_enabled: bool,
    vector_enabled: bool,
    hybrid_enabled: bool,
) -> RetrievalMode:
    if vector_enabled and fts_enabled and hybrid_enabled:
        return "hybrid"
    if vector_enabled:
        return "vector"
    if fts_enabled:
        return "fts"
    return "none"


def _document_result_to_retrieval(
    result: Any,
    *,
    collection_name: str,
    mode: RetrievalMode,
) -> RetrievalResult:
    metadata = _dict_metadata(getattr(result, "metadata", {}))
    doc_id = str(getattr(result, "doc_id", ""))
    path = str(getattr(result, "path", ""))
    source_id = str(getattr(result, "source_id", ""))
    chunk_index = int(getattr(result, "chunk_index", 0) or 0)
    return RetrievalResult(
        result_id=doc_id,
        title=str(getattr(result, "title", "")),
        text=str(getattr(result, "content", "")),
        source_type="knowledge_base",
        score=float(getattr(result, "score", 0.0)),
        mode=mode,
        provenance=RetrievalProvenance(
            source_type="knowledge_base",
            source_id=doc_id,
            collection=collection_name,
            metadata={
                **metadata,
                "path": path,
                "source_id": source_id,
                "chunk_index": str(chunk_index),
            },
        ),
        metadata={
            **metadata,
            "collection": collection_name,
            "doc_id": doc_id,
            "path": path,
            "source_id": source_id,
            "chunk_index": str(chunk_index),
        },
        raw=result,
    )


def _memory_item_to_retrieval(item: Any, *, mode: RetrievalMode) -> RetrievalResult:
    metadata = _dict_metadata(getattr(item, "metadata", {}))
    evidence = _dict_metadata(getattr(item, "evidence", {}))
    item_id = str(getattr(item, "item_id", ""))
    scope_type = str(getattr(item, "scope_type", ""))
    scope_id = str(getattr(item, "scope_id", ""))
    kind = str(getattr(item, "kind", ""))
    result_metadata = {
        **metadata,
        "item_id": item_id,
        "scope_type": scope_type,
        "scope_id": scope_id,
        "kind": kind,
        "source": str(getattr(item, "source", "")),
        "sensitivity": str(getattr(item, "sensitivity", "")),
        "visibility": str(getattr(item, "visibility", "shared")),
        "about_type": str(getattr(item, "about_type", "unknown")),
        "about_id": str(getattr(item, "about_id", "")),
        "origin_chat_id": str(getattr(item, "origin_chat_id", "")),
        "trust_tier": str(getattr(item, "trust_tier", "reported")),
        "pinned": bool(getattr(item, "pinned", False)),
        "evidence": evidence,
        "created_at": item.created_at.isoformat()
        if getattr(item, "created_at", None)
        else "",
    }
    return RetrievalResult(
        result_id=item_id,
        title=str(getattr(item, "title", "")),
        text=str(getattr(item, "content", "")),
        source_type="memory",
        score=float(getattr(item, "score", 0.0)),
        mode=mode,
        provenance=RetrievalProvenance(
            source_type="memory",
            source_id=item_id,
            scope_type=scope_type,
            scope_id=scope_id,
            kind=kind,
            metadata=metadata,
        ),
        metadata=result_metadata,
        raw=item,
    )


def _dict_metadata(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _source_id_from_result(result: RetrievalResult) -> str:
    """Extract the source document id from a retrieval result's metadata or raw."""
    source_id = str(result.metadata.get("source_id", ""))
    if source_id:
        return source_id
    raw = result.raw
    if raw is not None:
        return str(getattr(raw, "source_id", ""))
    return ""


def _chunk_index_from_result(result: RetrievalResult) -> int:
    """Extract the chunk index from a retrieval result's metadata or raw."""
    raw_val = result.metadata.get("chunk_index", "")
    if raw_val != "" and raw_val is not None:
        return int(raw_val)
    raw = result.raw
    if raw is not None:
        return int(getattr(raw, "chunk_index", 0) or 0)
    return 0
