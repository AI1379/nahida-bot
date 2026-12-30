"""Small, explainable recall signals; confidence never grants visibility."""

from __future__ import annotations

import math
from typing import Any
from dataclasses import replace

from nahida_bot.agent.memory.attribution import MemoryAttribution
from nahida_bot.agent.memory.models import MemoryItem
from nahida_bot.agent.retrieval.models import RetrievalResult


def bounded_score(value: object, default: float = 0.65) -> float:
    try:
        score = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return min(1.0, max(0.0, score)) if math.isfinite(score) else default


def assess_write(
    values: dict[str, Any],
    attribution: MemoryAttribution,
    kind: str,
    confirmed_accounts: list[str] | None = None,
) -> float:
    """Constrain a model's proposed confidence using the recorded evidence type."""
    from nahida_bot.agent.memory.attribution import is_human_evidence

    source = values.get("source", "plugin")
    requested = values.pop("confidence", None)
    authors = {
        ref.account_key for ref in attribution.evidence if is_human_evidence(ref)
    }
    subject = attribution.subject
    if source == "webui":
        basis, ceiling = "operator_assessment", 1.0
    elif subject.kind == "unknown":
        basis, ceiling = "unattributed", 0.5
    elif kind == "impression":
        basis, ceiling = "qualified_impression", 0.7
    elif subject.kind in {"account", "person"} and (
        subject.id in authors or authors.intersection(confirmed_accounts or [])
    ):
        basis, ceiling = "self_report", 0.95
    elif subject.kind == "account" and authors:
        basis, ceiling = "third_party_report", 0.75
    elif attribution.evidence:
        basis, ceiling = "recorded_evidence", 0.9
    else:
        basis, ceiling = "unverified", 0.65
    values["confidence_basis"] = basis
    values["evidence_count"] = len(
        {ref.canonical_key() for ref in attribution.evidence}
    )
    defaults = {
        "self_report": 0.9,
        "qualified_impression": 0.55,
        "recorded_evidence": 0.75,
        "third_party_report": 0.6,
        "operator_assessment": 0.65,
        "unverified": 0.5,
        "unattributed": 0.5,
    }
    return min(bounded_score(requested, defaults[basis]), ceiling)


def recall_quality(item: Any) -> float:
    """A bounded ranking adjustment, not a calibrated probability."""
    confidence = bounded_score(getattr(item, "confidence", None))
    importance = bounded_score(getattr(item, "importance", None), 0.5)
    metadata = getattr(item, "metadata", {}) or {}
    if not metadata.get("confidence_basis") and confidence == 1.0:
        confidence = 0.65  # Legacy default-full-confidence rows were not verified.
    return 0.7 + 0.25 * confidence + 0.05 * importance


def rank_memory_versions(
    results: list[RetrievalResult], limit: int
) -> list[RetrievalResult]:
    """Prefer visible updates without removing earlier versions from storage."""
    visible_ids = {result.result_id for result in results}
    successors: dict[str, list[str]] = {}
    for result in results:
        if isinstance(result.raw, MemoryItem):
            previous = result.raw.metadata.get("replaces_item_id")
            if previous in visible_ids:
                successors.setdefault(previous, []).append(result.result_id)
    ranked = [
        _annotate_version(result, successors.get(result.result_id, []))
        for result in results
    ]
    return sorted(ranked, key=lambda result: result.score, reverse=True)[
        : max(0, limit)
    ]


def _annotate_version(
    result: RetrievalResult, successors: list[str]
) -> RetrievalResult:
    score = result.score * (0.5 if successors else 1.0)
    raw = result.raw
    if isinstance(raw, MemoryItem):
        raw = replace(
            raw,
            score=score,
            metadata={
                **raw.metadata,
                "relevance_score": result.metadata.get("relevance_score", result.score),
                "quality_factor": result.metadata.get("quality_factor", 1.0),
                "visible_links": {"superseded_by": successors} if successors else {},
            },
        )
    return replace(result, score=score, raw=raw)
