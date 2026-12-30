"""SQLite data access for cron_jobs table."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Literal

import aiosqlite
import structlog

from nahida_bot.agent.control import resolve_agent_native
from nahida_bot.scheduler.models import CronJob

if TYPE_CHECKING:
    from nahida_bot.db.engine import DatabaseEngine

_logger = structlog.get_logger(__name__)


def _row_to_job(r: aiosqlite.Row) -> CronJob:
    """Convert a database row to a CronJob dataclass."""
    keys = r.keys()
    return CronJob(
        job_id=r["job_id"],
        platform=r["platform"],
        chat_id=r["chat_id"],
        session_key=r["session_key"],
        prompt=r["prompt"],
        mode=r["mode"],
        fire_at=r["fire_at"],
        interval_seconds=r["interval_seconds"],
        cron_expression=r["cron_expression"] if "cron_expression" in keys else None,
        max_runs=r["max_runs"],
        run_count=r["run_count"],
        is_active=bool(r["is_active"]),
        created_at=r["created_at"],
        next_fire_at=r["next_fire_at"],
        last_fired_at=r["last_fired_at"],
        workspace_id=r["workspace_id"],
        claimed_at=r["claimed_at"],
        failure_count=r["failure_count"],
        last_error=r["last_error"],
        session_mode=r["session_mode"] if "session_mode" in keys else "main",
        session_name=r["session_name"] if "session_name" in keys else None,
        chat_type=r["chat_type"] if "chat_type" in keys else "",
        created_by_user_id=(
            r["created_by_user_id"] if "created_by_user_id" in keys else ""
        ),
        created_from_session_id=(
            r["created_from_session_id"] if "created_from_session_id" in keys else ""
        ),
        created_from_chat_address=(
            r["created_from_chat_address"]
            if "created_from_chat_address" in keys
            else ""
        ),
        sender_account_key=(
            r["sender_account_key"] if "sender_account_key" in keys else ""
        ),
        timeout_seconds=r["timeout_seconds"] if "timeout_seconds" in keys else None,
        executor_type=(r["executor_type"] if "executor_type" in keys else "agent"),
        script_command=(r["script_command"] if "script_command" in keys else ""),
        script_working_dir=(
            r["script_working_dir"] if "script_working_dir" in keys else ""
        ),
        script_timeout_seconds=(
            r["script_timeout_seconds"] if "script_timeout_seconds" in keys else 30
        ),
    )


class CronRepository:
    """SQLite data access for scheduled cron jobs."""

    def __init__(
        self,
        engine: DatabaseEngine,
        *,
        loop_backend: Literal["python", "rust"] = "python",
    ) -> None:
        self._engine = engine
        self._native = resolve_agent_native(loop_backend)

    async def insert_job(self, job: CronJob) -> None:
        async with self._engine.write_transaction():
            await self._engine.execute(
                """
                INSERT INTO cron_jobs (
                    job_id, platform, chat_id, session_key, prompt, mode,
                    fire_at, interval_seconds, cron_expression, max_runs,
                    run_count, is_active, created_at, next_fire_at,
                    last_fired_at, workspace_id, claimed_at, failure_count,
                    last_error, session_mode, session_name, chat_type,
                    created_by_user_id, created_from_session_id,
                    created_from_chat_address, sender_account_key,
                    executor_type, script_command, script_working_dir,
                    script_timeout_seconds, timeout_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.platform,
                    job.chat_id,
                    job.session_key,
                    job.prompt,
                    job.mode,
                    job.fire_at,
                    job.interval_seconds,
                    job.cron_expression,
                    job.max_runs,
                    job.run_count,
                    int(job.is_active),
                    job.created_at,
                    job.next_fire_at,
                    job.last_fired_at,
                    job.workspace_id,
                    job.claimed_at,
                    job.failure_count,
                    job.last_error,
                    job.session_mode,
                    job.session_name,
                    job.chat_type,
                    job.created_by_user_id,
                    job.created_from_session_id,
                    job.created_from_chat_address,
                    job.sender_account_key,
                    job.executor_type,
                    job.script_command,
                    job.script_working_dir,
                    job.script_timeout_seconds,
                    job.timeout_seconds,
                ),
            )

    async def claim_due_jobs(
        self, now_iso: str, *, limit: int, exclude_job_ids: tuple[str, ...] = ()
    ) -> list[CronJob]:
        """Atomically claim due jobs for execution.

        A claimed job is hidden from subsequent polls until it is completed or
        marked failed, which prevents duplicate fires in this process and across
        multiple processes sharing the same SQLite database.
        """
        if limit <= 0:
            return []

        claimed: list[CronJob] = []
        # The same short transaction covers candidate selection and the CAS.
        # Rust sees only occurrence keys, never job prompts or database handles.
        plan = None
        if self._native is not None:
            plan = self._native.ClaimPlan(now_iso, limit, list(exclude_job_ids))
            limit = plan.scan_limit
            exclude_job_ids = ()
        exclusion = (
            f"AND job_id NOT IN ({','.join('?' for _ in exclude_job_ids)})"
            if exclude_job_ids
            else ""
        )
        async with self._engine.write_transaction():
            rows = await self._engine.fetch_all(
                f"""
                SELECT * FROM cron_jobs
                WHERE is_active = 1
                  AND claimed_at IS NULL
                  AND next_fire_at <= ?
                  {exclusion}
                ORDER BY next_fire_at
                LIMIT ?
                """,
                (now_iso, *exclude_job_ids, limit),
            )
            if plan is not None:
                indices = plan.select(
                    [(row["job_id"], row["next_fire_at"]) for row in rows]
                )
                rows = [rows[i] for i in indices]
            for row in rows:
                cursor = await self._engine.execute(
                    """
                    UPDATE cron_jobs
                    SET claimed_at = ?
                    WHERE job_id = ?
                      AND is_active = 1
                      AND claimed_at IS NULL
                      AND next_fire_at = ?
                    """,
                    (now_iso, row["job_id"], row["next_fire_at"]),
                )
                if cursor.rowcount > 0:
                    claimed.append(replace(_row_to_job(row), claimed_at=now_iso))
        return claimed

    async def _settle(
        self, job: CronJob, assignments: str, values: tuple[object, ...]
    ) -> bool:
        """Apply one decision only to its original occurrence and owner.

        All assignment clauses are private SQL constants. A concurrent admin
        stop is sticky, and a stale completion cannot touch a replacement job.
        """
        async with self._engine.write_transaction():
            cursor = await self._engine.execute(
                f"UPDATE cron_jobs SET claimed_at = NULL, {assignments} "
                "WHERE job_id = ? AND created_at = ? AND executor_type = ? "
                "AND next_fire_at = ? AND claimed_at IS ? AND is_active = 1",
                (
                    *values,
                    job.job_id,
                    job.created_at,
                    job.executor_type,
                    job.next_fire_at,
                    job.claimed_at,
                ),
            )
            if cursor.rowcount == 1:
                return True
            if job.claimed_at is not None:
                await self._engine.execute(
                    "UPDATE cron_jobs SET claimed_at = NULL "
                    "WHERE job_id = ? AND created_at = ? AND next_fire_at = ? "
                    "AND claimed_at = ? AND is_active = 0",
                    (job.job_id, job.created_at, job.next_fire_at, job.claimed_at),
                )
            return False

    async def release_claim(self, job: CronJob) -> bool:
        """Keep the due time and counters when dispatch was ruled out."""
        return await self._settle(job, "next_fire_at = ?", (job.next_fire_at,))

    async def block_fire(self, job: CronJob, reason: str) -> bool:
        return await self._settle(job, "is_active = 0, last_error = ?", (reason,))

    async def get_jobs_by_chat(
        self,
        session_key: str,
        *,
        active_only: bool = True,
    ) -> list[CronJob]:
        if active_only:
            rows = await self._engine.fetch_all(
                """
                SELECT * FROM cron_jobs
                WHERE session_key = ? AND is_active = 1
                ORDER BY next_fire_at
                """,
                (session_key,),
            )
        else:
            rows = await self._engine.fetch_all(
                """
                SELECT * FROM cron_jobs
                WHERE session_key = ?
                ORDER BY next_fire_at
                """,
                (session_key,),
            )
        return [_row_to_job(r) for r in rows]

    async def get_job(self, job_id: str) -> CronJob | None:
        row = await self._engine.fetch_one(
            "SELECT * FROM cron_jobs WHERE job_id = ?",
            (job_id,),
        )
        if row is None:
            return None
        return _row_to_job(row)

    async def complete_fire(
        self,
        job: CronJob,
        *,
        next_fire_at: str | None,
        fired_at: str,
    ) -> bool:
        return await self._settle(
            job,
            "run_count = run_count + 1, last_fired_at = ?, next_fire_at = ?, "
            "failure_count = 0, last_error = NULL, is_active = ?",
            (fired_at, next_fire_at or fired_at, int(next_fire_at is not None)),
        )

    async def skip_stale_fire(
        self,
        job: CronJob,
        *,
        next_fire_at: str | None,
        skipped_at: str,
    ) -> bool:
        if next_fire_at is not None:
            return await self._settle(job, "next_fire_at = ?", (next_fire_at,))
        return await self._settle(
            job,
            "next_fire_at = ?, is_active = 0, last_error = 'skipped_stale'",
            (skipped_at,),
        )

    async def mark_failed(
        self,
        job: CronJob,
        *,
        retry_at: str,
        error: str,
        deactivate: bool,
    ) -> bool:
        return await self._settle(
            job,
            "failure_count = failure_count + 1, last_error = ?, is_active = ?, next_fire_at = ?",
            (error, int(not deactivate), retry_at),
        )

    async def cancel_job(self, job_id: str, *, reason: str | None = None) -> bool:
        async with self._engine.write_transaction():
            cursor = await self._engine.execute(
                """
                UPDATE cron_jobs
                SET is_active = 0,
                    last_error = COALESCE(?, last_error)
                WHERE job_id = ? AND is_active = 1
                """,
                (reason, job_id),
            )
            return cursor.rowcount > 0

    async def activate_job(self, job_id: str, *, next_fire_at: str) -> bool:
        """Reactivate an inactive, unclaimed job with a newly computed fire time."""
        async with self._engine.write_transaction():
            cursor = await self._engine.execute(
                """
                UPDATE cron_jobs
                SET is_active = 1,
                    claimed_at = NULL,
                    next_fire_at = ?,
                    failure_count = 0,
                    last_error = NULL
                WHERE job_id = ?
                  AND is_active = 0
                  AND claimed_at IS NULL
                """,
                (next_fire_at, job_id),
            )
            return cursor.rowcount > 0

    async def update_job(
        self,
        job_id: str,
        *,
        prompt: str,
        mode: str,
        fire_at: str | None,
        interval_seconds: int | None,
        cron_expression: str | None,
        max_runs: int | None,
        next_fire_at: str,
        session_mode: str,
        session_name: str | None,
        executor_type: str,
        script_command: str,
        script_working_dir: str,
        script_timeout_seconds: int,
        timeout_seconds: int | None = None,
    ) -> bool:
        """Update an unclaimed job. Returns False if it cannot update."""
        async with self._engine.write_transaction():
            cursor = await self._engine.execute(
                """
                UPDATE cron_jobs
                SET prompt = ?,
                    mode = ?,
                    fire_at = ?,
                    interval_seconds = ?,
                    cron_expression = ?,
                    max_runs = ?,
                    next_fire_at = ?,
                    session_mode = ?,
                    session_name = ?,
                    executor_type = ?,
                    script_command = ?,
                    script_working_dir = ?,
                    script_timeout_seconds = ?,
                    timeout_seconds = ?,
                    failure_count = 0,
                    last_error = NULL
                WHERE job_id = ?
                  AND claimed_at IS NULL
                """,
                (
                    prompt,
                    mode,
                    fire_at,
                    interval_seconds,
                    cron_expression,
                    max_runs,
                    next_fire_at,
                    session_mode,
                    session_name,
                    executor_type,
                    script_command,
                    script_working_dir,
                    script_timeout_seconds,
                    timeout_seconds,
                    job_id,
                ),
            )
            return cursor.rowcount > 0

    async def delete_job(self, job_id: str) -> bool:
        async with self._engine.write_transaction():
            cursor = await self._engine.execute(
                "DELETE FROM cron_jobs WHERE job_id = ? AND claimed_at IS NULL",
                (job_id,),
            )
            return cursor.rowcount > 0

    async def count_active_jobs_by_chat(self, session_key: str) -> int:
        row = await self._engine.fetch_one(
            """
            SELECT COUNT(*) AS count
            FROM cron_jobs
            WHERE session_key = ? AND is_active = 1
            """,
            (session_key,),
        )
        return int(row["count"]) if row is not None else 0

    async def release_stale_claims(self) -> int:
        """Recover after exclusive startup. An orphan claim is not a non-start."""
        async with self._engine.write_transaction():
            held = await self._engine.execute(
                "UPDATE cron_jobs SET is_active = 0, claimed_at = NULL, "
                "last_error = 'script_recovery_required' "
                "WHERE claimed_at IS NOT NULL AND executor_type = 'script_then_agent'"
            )
            released = await self._engine.execute(
                "UPDATE cron_jobs SET claimed_at = NULL "
                "WHERE claimed_at IS NOT NULL AND executor_type = 'agent'"
            )
        if held.rowcount:
            _logger.warning("scheduler.script_recovery_required", count=held.rowcount)
        return released.rowcount

    async def insert_job_with_quota(
        self,
        job: CronJob,
        *,
        max_per_chat: int,
    ) -> None:
        """Atomic count-check-then-insert. Raises ValueError if quota exceeded."""
        async with self._engine.write_transaction():
            row = await self._engine.fetch_one(
                """
                SELECT COUNT(*) AS count
                FROM cron_jobs
                WHERE session_key = ? AND is_active = 1
                """,
                (job.session_key,),
            )
            count = int(row["count"]) if row is not None else 0
            if count >= max_per_chat:
                raise ValueError(
                    f"active scheduled task limit reached for this chat "
                    f"({max_per_chat})"
                )
            await self._engine.execute(
                """
                INSERT INTO cron_jobs (
                    job_id, platform, chat_id, session_key, prompt, mode,
                    fire_at, interval_seconds, cron_expression, max_runs,
                    run_count, is_active, created_at, next_fire_at,
                    last_fired_at, workspace_id, claimed_at, failure_count,
                    last_error, session_mode, session_name, chat_type,
                    created_by_user_id, created_from_session_id,
                    created_from_chat_address, sender_account_key,
                    executor_type, script_command, script_working_dir,
                    script_timeout_seconds, timeout_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.job_id,
                    job.platform,
                    job.chat_id,
                    job.session_key,
                    job.prompt,
                    job.mode,
                    job.fire_at,
                    job.interval_seconds,
                    job.cron_expression,
                    job.max_runs,
                    job.run_count,
                    int(job.is_active),
                    job.created_at,
                    job.next_fire_at,
                    job.last_fired_at,
                    job.workspace_id,
                    job.claimed_at,
                    job.failure_count,
                    job.last_error,
                    job.session_mode,
                    job.session_name,
                    job.chat_type,
                    job.created_by_user_id,
                    job.created_from_session_id,
                    job.created_from_chat_address,
                    job.sender_account_key,
                    job.executor_type,
                    job.script_command,
                    job.script_working_dir,
                    job.script_timeout_seconds,
                    job.timeout_seconds,
                ),
            )

    async def get_all_active_jobs(self) -> list[CronJob]:
        rows = await self._engine.fetch_all(
            "SELECT * FROM cron_jobs WHERE is_active = 1 ORDER BY next_fire_at"
        )
        return [_row_to_job(r) for r in rows]

    async def list_all_jobs(
        self,
        *,
        active: str = "all",
        limit: int = 100,
    ) -> list[CronJob]:
        """List all jobs, optionally filtered by active status.

        Args:
            active: "true" = active only, "false" = inactive only, "all" = everything.
            limit: Maximum rows.
        """
        if active == "true":
            rows = await self._engine.fetch_all(
                "SELECT * FROM cron_jobs WHERE is_active = 1 ORDER BY next_fire_at LIMIT ?",
                (limit,),
            )
        elif active == "false":
            rows = await self._engine.fetch_all(
                "SELECT * FROM cron_jobs WHERE is_active = 0 ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        else:
            rows = await self._engine.fetch_all(
                "SELECT * FROM cron_jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        return [_row_to_job(r) for r in rows]
