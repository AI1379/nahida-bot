"""Durable M4 decisions and effects. Pass opaque IDs, digests and receipt references only."""

from __future__ import annotations

from dataclasses import dataclass
from sqlite3 import Row
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from nahida_bot.db.engine import DatabaseEngine


class CoordinationConflict(ValueError):
    """The supplied evidence does not match the durable operation or version."""


@dataclass(frozen=True, slots=True)
class EffectRecord:
    fresh: bool
    state: str
    receipt: str | None
    attempt_id: str | None = None


def _require_ids(*values: str) -> None:
    if any(not isinstance(v, str) or not v.strip() or len(v) > 1024 for v in values):
        raise ValueError("Expected non-empty, bounded coordination identifiers")


class CoordinationStore:
    """All read/check/write sequences run under the engine's BEGIN IMMEDIATE."""

    def __init__(self, engine: DatabaseEngine) -> None:
        self._engine = engine

    async def version(self, session_id: str) -> int:
        _require_ids(session_id)
        row = await self._engine.fetch_one(
            "SELECT version FROM coordination_decisions "
            "WHERE session_id = ? ORDER BY version DESC LIMIT 1",
            (session_id,),
        )
        return int(row[0]) if row else 0

    async def commit_decision(
        self,
        *,
        session_id: str,
        commit_id: str,
        task_id: str,
        revision: int,
        expected_version: int,
        fingerprint: str,
    ) -> int:
        """Replay by key before checking freshness, including after later commits."""
        _require_ids(session_id, commit_id, task_id, fingerprint)
        if (
            any(
                type(n) is not int or not 0 <= n < 2**63
                for n in (revision, expected_version)
            )
            or expected_version == 2**63 - 1
        ):
            raise ValueError(
                "Expected non-negative SQLite integer revision and version"
            )
        version = expected_version + 1
        decision = (session_id, task_id, revision, version, fingerprint)
        async with self._engine.write_transaction():
            row = await self._engine.fetch_one(
                "SELECT session_id, task_id, revision, version, fingerprint "
                "FROM coordination_decisions WHERE commit_id = ?",
                (commit_id,),
            )
            if row:
                if tuple(row) != decision:
                    raise CoordinationConflict("Commit ID reused with different inputs")
                return version
            if await self.version(session_id) != expected_version:
                raise CoordinationConflict("Session version mismatch")
            if await self._engine.fetch_one(
                "SELECT 1 FROM coordination_decisions "
                "WHERE session_id = ? AND task_id = ? AND revision > ? LIMIT 1",
                (session_id, task_id, revision),
            ):
                raise CoordinationConflict("Stale task revision")
            cursor = await self._engine.execute(
                "INSERT INTO coordination_decisions "
                "(commit_id, session_id, task_id, revision, version, fingerprint) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (commit_id, *decision),
            )
            if cursor.rowcount != 1:
                raise CoordinationConflict("Decision not recorded")
            return version

    async def _effect(
        self, scope: str, operation_id: str, fingerprint: str
    ) -> Row | None:
        _require_ids(scope, operation_id, fingerprint)
        row = await self._engine.fetch_one(
            "SELECT kind, fingerprint, state, receipt, attempt_id "
            "FROM coordination_effects WHERE scope = ? AND operation_id = ?",
            (scope, operation_id),
        )
        if row and row["fingerprint"] != fingerprint:
            raise CoordinationConflict("Effect fingerprint mismatch")
        return row

    async def get_effect(
        self,
        *,
        scope: str,
        operation_id: str,
        fingerprint: str,
        include_unstarted: bool = False,
    ) -> EffectRecord | None:
        """Read evidence without creating a dispatch or granting a retry."""
        row = await self._effect(scope, operation_id, fingerprint)
        if not row or (row["state"] == "unstarted" and not include_unstarted):
            return None
        return EffectRecord(False, row["state"], row["receipt"])

    async def begin_effect(
        self, *, scope: str, operation_id: str, kind: str, fingerprint: str
    ) -> EffectRecord:
        """Only a fresh result authorizes dispatch, after the transaction commits."""
        _require_ids(scope, operation_id, kind, fingerprint)
        attempt_id = uuid4().hex
        async with self._engine.write_transaction():
            cursor = await self._engine.execute(
                "INSERT INTO coordination_effects "
                "(scope, operation_id, kind, fingerprint, attempt_id, state) "
                "VALUES (?, ?, ?, ?, ?, 'dispatching') "
                "ON CONFLICT(scope, operation_id) DO UPDATE SET "
                "attempt_id = excluded.attempt_id, state = 'dispatching' "
                "WHERE state = 'unstarted' AND kind = excluded.kind "
                "AND fingerprint = excluded.fingerprint",
                (scope, operation_id, kind, fingerprint, attempt_id),
            )
            if cursor.rowcount == 1:
                return EffectRecord(True, "dispatching", None, attempt_id)
            row = await self._effect(scope, operation_id, fingerprint)
            if not row or row["state"] == "unstarted" or row["kind"] != kind:
                raise CoordinationConflict("Effect request mismatch or not recorded")
            return EffectRecord(False, row["state"], row["receipt"])

    async def abort_unstarted(
        self, *, scope: str, operation_id: str, fingerprint: str, attempt_id: str
    ) -> bool:
        """Release only a proven non-start. Keep the immutable request binding."""
        async with self._engine.write_transaction():
            cursor = await self._engine.execute(
                "UPDATE coordination_effects SET state = 'unstarted' "
                "WHERE scope = ? AND operation_id = ? AND fingerprint = ? "
                "AND attempt_id = ? AND state = 'dispatching'",
                (scope, operation_id, fingerprint, attempt_id),
            )
            return cursor.rowcount == 1

    async def confirm_effect(
        self,
        *,
        scope: str,
        operation_id: str,
        fingerprint: str,
        receipt: str,
        attempt_id: str | None = None,
    ) -> None:
        """A trusted receipt may also reconcile a previously unknown outcome."""
        _require_ids(receipt)
        await self._finish_effect(scope, operation_id, fingerprint, attempt_id, receipt)

    async def unknown_effect(
        self,
        *,
        scope: str,
        operation_id: str,
        fingerprint: str,
        attempt_id: str | None = None,
    ) -> None:
        await self._finish_effect(scope, operation_id, fingerprint, attempt_id, None)

    async def _finish_effect(
        self,
        scope: str,
        operation_id: str,
        fingerprint: str,
        attempt_id: str | None,
        receipt: str | None,
    ) -> None:
        async with self._engine.write_transaction():
            row = await self._effect(scope, operation_id, fingerprint)
            if not row or row["state"] == "unstarted":
                raise CoordinationConflict("No dispatched effect")
            if attempt_id is not None and attempt_id != row["attempt_id"]:
                raise CoordinationConflict("Stale effect attempt")
            if row["state"] == "confirmed":
                if receipt is not None and receipt != row["receipt"]:
                    raise CoordinationConflict("Conflicting effect receipt")
                return
            state = "confirmed" if receipt is not None else "unknown"
            cursor = await self._engine.execute(
                "UPDATE coordination_effects SET state = ?, receipt = ? "
                "WHERE scope = ? AND operation_id = ?",
                (state, receipt, scope, operation_id),
            )
            if cursor.rowcount != 1:
                raise CoordinationConflict("Effect outcome not recorded")

    async def pending_counts(self) -> dict[str, int]:
        counts = {"dispatching": 0, "unknown": 0}
        for row in await self._engine.fetch_all(
            "SELECT state, count(*) FROM coordination_effects "
            "WHERE state IN ('dispatching', 'unknown') GROUP BY state"
        ):
            counts[row[0]] = row[1]
        return counts

    async def recover_pending(self) -> int:
        """At startup only, before admitting work, fence all unacknowledged sends."""
        async with self._engine.write_transaction():
            # Only tasks registered by this coordinator are known to have lost
            # their driver. Never reinterpret legacy or remote tasks as local.
            await self._engine.execute(
                "UPDATE background_tasks SET status='lost',terminal_state='incomplete',"
                "terminal_reason='host_restarted',ended_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
                "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE task_id IN (SELECT task_id FROM coordination_active_children) "
                "AND runtime='subagent' AND status IN ('queued','running') AND ended_at IS NULL"
            )
            await self._engine.execute("DELETE FROM coordination_active_children")
            cursor = await self._engine.execute(
                "UPDATE coordination_effects SET state = 'unknown' "
                "WHERE state = 'dispatching'"
            )
            return cursor.rowcount
