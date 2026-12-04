"""Operator-only memory overview and evidence drill-down, without model calls."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Awaitable, Callable, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from nahida_bot.agent.memory.attribution import (
    EvidenceRef,
    MemoryAttribution,
    item_subject,
)
from nahida_bot.agent.memory.models import MemoryItem, MemoryRecord
from nahida_bot.agent.memory.portability import normalize_portable
from nahida_bot.gateway.deps import get_application
from nahida_bot.gateway.routes.memory import (
    MemoryItemResponse,
    MemoryTurnResponse,
    _item_response,
    _memory_service,
    _turn_response,
)

router = APIRouter()


class MemoryScopeSummary(BaseModel):
    scope_type: str
    scope_id: str
    active: int
    restricted: int
    last_updated_at: str


class MemoryOverviewResponse(BaseModel):
    total: int
    active: int
    archived: int
    restricted: int
    without_subject: int
    without_evidence: int
    last_updated_at: str = ""
    candidates: dict[str, int] = Field(default_factory=dict)
    scopes: list[MemoryScopeSummary] = Field(default_factory=list)
    scopes_truncated: bool = False
    soft_scope: bool = False
    automatic_recall_enabled: bool = False


class MemoryEvidenceResponse(BaseModel):
    reference: dict[str, Any]
    turn: MemoryTurnResponse | None = None
    status: str
    excerpt_truncated: bool = False


class MemoryLinkResponse(BaseModel):
    item_id: str
    relation: str
    title: str = ""
    status: str = "unavailable"


class AddressPreferenceResponse(BaseModel):
    preferred_name: str = ""
    avoided_names: list[str] = Field(default_factory=list)
    applies_to: str = "chat"


class MemoryDetailResponse(BaseModel):
    item: MemoryItemResponse
    subject: dict[str, Any]
    portable: bool
    evidence: list[MemoryEvidenceResponse]
    evidence_truncated: bool = False
    replaces_item_id: str = ""
    confidence_basis: str = "legacy/unverified"
    address_preference: AddressPreferenceResponse | None = None
    links: list[MemoryLinkResponse] = Field(default_factory=list)
    links_truncated: bool = False


@router.get("/api/memory/overview", response_model=MemoryOverviewResponse)
async def memory_overview(
    scope_type: str = Query(default=""),
    scope_id: str = Query(default=""),
    app=Depends(get_application),
) -> MemoryOverviewResponse:
    service = _memory_service(app)
    inspect = cast(
        Callable[..., Awaitable[dict[str, Any]]] | None,
        getattr(service.store, "inspect_overview", None),
    )
    if not callable(inspect):
        raise HTTPException(status_code=503, detail="Memory overview is unavailable")
    summary = await inspect(scope_type.strip(), scope_id.strip())
    cfg = getattr(
        getattr(getattr(app, "settings", None), "memory", None), "retrieval", None
    )
    return MemoryOverviewResponse(
        **summary,
        soft_scope=service.soft_scope,
        automatic_recall_enabled=getattr(cfg, "automatic_recall_enabled", False)
        is True,
    )


@router.get("/api/memory/items/{item_id}", response_model=MemoryDetailResponse)
async def memory_item_detail(
    item_id: str, app=Depends(get_application)
) -> MemoryDetailResponse:
    service = _memory_service(app)
    inspect = cast(
        Callable[[str], Awaitable[MemoryItem | None]] | None,
        getattr(service.store, "inspect_item", None),
    )
    if callable(inspect):
        item = await inspect(item_id)
    else:
        items = await service.store.get_items_by_ids([item_id])
        item = items[0] if items else None
    if item is None:
        raise HTTPException(status_code=404, detail="Memory item not found")
    refs = MemoryAttribution.parse(item.metadata).evidence
    records = {}
    read_turns = cast(
        Callable[[list[int]], Awaitable[list[MemoryRecord]]] | None,
        getattr(service.store, "get_turns_by_ids", None),
    )
    if callable(read_turns):
        records = {
            record.turn_id: record
            for record in await read_turns(
                list(dict.fromkeys(ref.turn_id for ref in refs[:50] if ref.turn_id > 0))
            )
        }
    evidence = []
    for ref in refs[:50]:
        record = records.get(ref.turn_id)
        if record is None and ref.turn_id == 0 and ref.message_id and ref.session_id:
            record = await service.find_turn_by_message_id(
                ref.message_id, session_id=ref.session_id, chat_address=ref.chat_id
            )
        evidence.append(_evidence_view(ref, record))
    links, links_truncated = await _links_for_operator(service.store, item)
    address = None
    if (
        item.metadata.get("preference_key") == "address"
        or item.metadata.get("relation") == "alias"
    ):
        avoided = item.metadata.get("avoided_names", [])
        address = AddressPreferenceResponse(
            preferred_name=str(
                item.metadata.get("preferred_name", item.metadata.get("alias", ""))
            ),
            avoided_names=[value for value in avoided if isinstance(value, str)]
            if isinstance(avoided, list)
            else [],
            applies_to=str(item.metadata.get("address_scope", "chat")),
        )
    return MemoryDetailResponse(
        item=_item_response(item),
        subject=asdict(item_subject(item)),
        portable=normalize_portable(item.metadata.get("portable")),
        evidence=evidence,
        evidence_truncated=len(refs) > 50,
        replaces_item_id=str(item.metadata.get("replaces_item_id") or ""),
        confidence_basis=str(
            item.metadata.get("confidence_basis", "legacy/unverified")
        ),
        address_preference=address,
        links=links,
        links_truncated=links_truncated,
    )


async def _links_for_operator(
    store: Any, item: MemoryItem
) -> tuple[list[MemoryLinkResponse], bool]:
    from nahida_bot.agent.memory.relations import item_links

    pairs = [
        (identifier, relation)
        for relation, ids in item_links(item.metadata).items()
        for identifier in ids
    ]
    reader = cast(
        Callable[[list[str]], Awaitable[list[MemoryItem]]] | None,
        getattr(store, "related_items", None),
    )
    if callable(reader):
        for other in await reader([item.item_id]):
            pairs.extend(
                (
                    other.item_id,
                    "superseded_by" if relation == "supersedes" else relation,
                )
                for relation, ids in item_links(other.metadata).items()
                if item.item_id in ids
            )
    pairs = list(dict.fromkeys(pairs))
    result = []
    inspect = cast(
        Callable[[str], Awaitable[MemoryItem | None]] | None,
        getattr(store, "inspect_item", None),
    )
    for identifier, relation in pairs[:20]:
        linked = await inspect(identifier) if callable(inspect) else None
        result.append(
            MemoryLinkResponse(
                item_id=identifier,
                relation=relation,
                title=linked.title if linked else "",
                status=linked.status if linked else "unavailable",
            )
        )
    return result, len(pairs) > 20


def _evidence_view(
    ref: EvidenceRef, record: MemoryRecord | None
) -> MemoryEvidenceResponse:
    state = "available" if record is not None else "missing"
    if record is not None:
        actual = EvidenceRef.from_record(record)
        if any(
            expected and expected != found
            for expected, found in (
                (ref.session_id, actual.session_id),
                (ref.chat_id, actual.chat_id),
                (ref.account_key, actual.account_key),
                (ref.message_id, actual.message_id),
                (ref.role, actual.role),
            )
        ):
            record, state = None, "mismatch"
    turn = _turn_response(record) if record is not None else None
    truncated = turn is not None and len(turn.content) > 12000
    if turn is not None:
        turn.content = turn.content[:12000]
    return MemoryEvidenceResponse(
        reference=asdict(ref), turn=turn, status=state, excerpt_truncated=truncated
    )
