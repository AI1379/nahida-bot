"""Rank an authorized memory candidate pool without scope-order starvation."""

from __future__ import annotations

from dataclasses import replace

from nahida_bot.agent.memory.assessment import recall_quality
from nahida_bot.agent.retrieval.models import RetrievalResult
from nahida_bot.agent.storage.vector import fuse_hybrid_rankings


class MemoryCandidatePool:
    def __init__(self, min_score: float) -> None:
        self._min_score = min_score
        self._channels: dict[str, dict[str, RetrievalResult]] = {}

    def add(self, items: list[RetrievalResult]) -> None:
        for item in items:
            score = -item.score if item.mode == "fts" and item.score < 0 else item.score
            if score < self._min_score:
                continue
            normalized = replace(item, score=score)
            bucket = self._channels.setdefault(item.mode, {})
            old = bucket.get(item.result_id)
            if old is None or score > old.score:
                bucket[item.result_id] = normalized

    def rank(self, *, query: str, limit: int) -> list[RetrievalResult]:
        channels = [
            self._ordered(name) for name, values in self._channels.items() if values
        ]
        if not channels:
            return []
        by_id = {item.result_id: item for channel in channels for item in channel}
        if len(channels) == 1:
            scores = _single_channel_scores(channels[0], query)
        else:
            scores = dict(
                fuse_hybrid_rankings(
                    [item.result_id for item in self._ordered("fts")],
                    [item.result_id for item in self._ordered("vector")],
                    limit=len(by_id),
                )
            )
        scored = [
            _adjust_quality(by_id[identifier], base, len(channels) > 1)
            for identifier, base in scores.items()
        ]
        return sorted(scored, key=lambda item: item.score, reverse=True)[:limit]

    def _ordered(self, name: str) -> list[RetrievalResult]:
        return sorted(
            self._channels.get(name, {}).values(),
            key=lambda item: item.score,
            reverse=True,
        )


def _single_channel_scores(
    items: list[RetrievalResult], query: str
) -> dict[str, float]:
    positive = [item.score for item in items if item.score > 0]
    fallback = min(positive) * 0.5 if positive else 1.0
    result = {}
    for item in items:
        if item.mode == "vector":
            score = (item.score + 1) / 2
        else:
            score = item.score if item.score > 0 and query else fallback
        result[item.result_id] = score
    return result


def _adjust_quality(
    item: RetrievalResult, base: float, hybrid: bool
) -> RetrievalResult:
    quality = recall_quality(item.raw)
    return replace(
        item,
        score=base * quality,
        mode="hybrid" if hybrid else item.mode,
        metadata={**item.metadata, "relevance_score": base, "quality_factor": quality},
    )
