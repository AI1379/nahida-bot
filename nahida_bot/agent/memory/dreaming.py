"""Checkpointed conversation processing; scheduling is only a trigger."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import structlog

from nahida_bot.agent.memory.attribution import EvidenceRef
from nahida_bot.agent.memory.consolidation import MemoryConsolidator
from nahida_bot.agent.memory.models import (
    ConsolidationOutcome,
    MemoryCandidate,
    MemoryChanges,
    MemoryRecord,
)
from nahida_bot.agent.memory.scope import resolve_scope_from_session
from nahida_bot.agent.providers.errors import ProviderInputRejectedError

logger = structlog.get_logger(__name__)


def dream_failure(error: str) -> dict[str, str]:
    """Delay a failed session without advancing its successful turn cursor."""
    return {
        "memory_dream_error": error[:500] or "dreaming failed",
        "memory_dream_retry_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }


def _record_event_sort_key(record: MemoryRecord) -> tuple[str, int, int]:
    """Order batch records by event time so questions precede acknowledged replies."""
    ref = EvidenceRef.from_record(record)
    # When platform timestamps tie (e.g. second-granularity acks), present
    # user input before assistant delivery.
    role_rank = 0 if record.turn.role == "user" else 1
    return (ref.timestamp, role_rank, record.turn_id)


def build_dream_batch(
    records: list[MemoryRecord], *, max_chars: int
) -> tuple[list[MemoryRecord], str]:
    """Preserve entire records and identity in event order; unconsumed records stay pending."""
    selected: list[MemoryRecord] = []
    encoded: list[tuple[MemoryRecord, str]] = []
    size = 0
    for record in records:
        line = json.dumps(
            {**asdict(EvidenceRef.from_record(record)), "content": record.turn.content},
            ensure_ascii=False,
        )
        if size + len(line) + 1 > max_chars:
            break
        selected.append(record)
        encoded.append((record, line))
        size += len(line) + 1
    encoded.sort(key=lambda pair: _record_event_sort_key(pair[0]))
    return selected, "\n".join(line for _, line in encoded)


class MemoryDreamingService:
    def __init__(self, memory: Any, *, app_name: str = "the assistant") -> None:
        self._memory = memory
        self._app_name = app_name

    async def _prepare_batch(
        self,
        session_id: str,
        batch: list[MemoryRecord],
        conversation: str,
        *,
        provider: Any,
        model: str | None,
        workspace_id: str | None,
    ) -> tuple[MemoryChanges, str]:
        scope_type, scope_id = resolve_scope_from_session(session_id)
        if conversation:
            consolidator = MemoryConsolidator(
                self._memory,
                app_name=self._app_name,
                default_scope_type=scope_type,
                default_scope_id=scope_id,
            )
            try:
                changes = await consolidator.prepare_turn(
                    session_id=session_id,
                    user_message=conversation,
                    workspace_id=workspace_id,
                    dream_provider=provider,
                    dream_model=model,
                    run_rules=False,
                    records=batch,
                )
                return changes, ""
            except ProviderInputRejectedError:
                reason = "provider_input_rejected"
        else:
            reason = "record_exceeds_input_budget"

        turn_ids = [r.turn_id for r in batch]
        review = MemoryCandidate(
            candidate_id=f"cand_{uuid4().hex}",
            scope_type=scope_type,
            scope_id=scope_id,
            kind="dream_batch",
            title="Conversation batch awaiting memory review",
            content=reason,
            confidence=0.0,
            evidence={"session_id": session_id, "turn_ids": turn_ids},
            metadata={
                "session_id": session_id,
                "workspace_id": workspace_id or "",
                "rejection_reason": reason,
                "batch_turn_ids": turn_ids,
            },
        )
        return MemoryChanges(candidates=[review]), reason

    async def run_session(
        self,
        session_id: str,
        *,
        provider: Any,
        model: str | None = None,
        workspace_id: str | None = None,
        turn_limit: int = 40,
        max_chars: int = 12000,
    ) -> ConsolidationOutcome:
        meta = await self._memory.get_session_meta(session_id)
        last_id = int(meta.get("memory_dream_last_turn_id") or 0)
        reset_at = str(meta.get("history_reset_at") or "")
        try:
            records = await self._memory.get_turns_after(
                session_id, last_id, limit=turn_limit
            )
            if not records:
                return ConsolidationOutcome("empty", last_turn_id=last_id)
            batch, conversation = build_dream_batch(records, max_chars=max_chars)
            if not batch:
                # Keep an oversized leading record intact for operator review.
                batch = records[:1]
            batch_max_turn_id = max(r.turn_id for r in batch)
            batch_turn_ids = [r.turn_id for r in batch]
            logger.debug(
                "scheduler.memory_dreaming_session_start",
                session_id=session_id,
                new_turns=len(batch),
                last_turn_id=last_id,
                model=model or "",
            )
            changes, deferred_reason = await self._prepare_batch(
                session_id,
                batch,
                conversation,
                provider=provider,
                model=model,
                workspace_id=workspace_id,
            )
            applied = await self._memory.apply_memory_changes(
                changes,
                session_id=session_id,
                expected_turn_id=last_id,
                last_turn_id=batch_max_turn_id,
                expected_reset_at=reset_at,
                required_turn_ids=batch_turn_ids,
            )
            if applied < 0:
                return ConsolidationOutcome("stale", last_turn_id=last_id)
            if deferred_reason:
                logger.warning(
                    "memory_dreaming.batch_deferred",
                    session_id=session_id,
                    first_turn_id=batch[0].turn_id,
                    last_turn_id=batch_max_turn_id,
                    turn_count=len(batch),
                    reason=deferred_reason,
                )
                return ConsolidationOutcome(
                    "deferred", last_turn_id=batch_max_turn_id, error=deferred_reason
                )
            logger.debug(
                "scheduler.memory_dreaming_session_done",
                session_id=session_id,
                applied=applied,
                max_turn_id=batch_max_turn_id,
                deferred=sum(c.status == "pending" for c in changes.candidates),
            )
            return ConsolidationOutcome(
                "applied", applied=applied, last_turn_id=batch_max_turn_id
            )
        except Exception as exc:
            logger.warning(
                "memory_dreaming.batch_failed",
                session_id=session_id,
                last_turn_id=last_id,
                error=str(exc),
            )
            await self._memory.update_session_meta(session_id, dream_failure(str(exc)))
            return ConsolidationOutcome("failed", last_turn_id=last_id, error=str(exc))
