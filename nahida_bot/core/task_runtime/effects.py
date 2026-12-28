"""Trusted operation keys and observation of channel/ingress side effects."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4

import structlog

from nahida_bot.db.repositories.coordination import CoordinationStore

logger = structlog.get_logger(__name__)


def digest(*parts: object) -> str:
    data = json.dumps(parts, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


class EffectUnconfirmed(RuntimeError):
    """There is no evidence that authorizes a new dispatch."""


@dataclass(slots=True)
class Effect:
    """One logical operation, not an invocation ID or a retry counter."""

    scope: str
    operation_id: str
    fingerprint: str
    replayed: bool = False

    @asynccontextmanager
    async def issue(
        self, store: CoordinationStore, kind: str
    ) -> AsyncIterator[Attempt]:
        key = dict(
            scope=self.scope,
            operation_id=self.operation_id,
            fingerprint=self.fingerprint,
        )
        record = await store.begin_effect(kind=kind, **key)
        if not record.fresh:
            if record.state != "confirmed" or not record.receipt:
                raise EffectUnconfirmed(
                    "Operation awaiting reconciliation; do not resend"
                )
            self.replayed = True
            yield Attempt(receipt=record.receipt)
            return
        if not record.attempt_id:
            raise EffectUnconfirmed("Missing operation attempt")
        key["attempt_id"] = record.attempt_id
        attempt = Attempt()
        try:
            yield attempt
            if not attempt.receipt:
                raise EffectUnconfirmed("Missing acknowledgement")
            await store.confirm_effect(**key, receipt=attempt.receipt)
        except BaseException:
            # An interrupted confirmation may already have committed. The
            # conditional update cannot downgrade it. A crash leaves dispatching,
            # which is also non-retryable until the next boot reconciles it.
            try:
                if attempt.started:
                    await store.unknown_effect(**key)
                else:
                    await store.abort_unstarted(**key)
            except Exception:
                logger.warning("coordination.unsettled", kind=kind)
            raise


@dataclass(slots=True)
class Attempt:
    started: bool = False
    receipt: str | None = None


def fresh_operation() -> str:
    """For notifications without a stable caller key, never dedup by content."""
    return uuid4().hex
