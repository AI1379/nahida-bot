"""Pure-asyncio cron scheduler with SQLite persistence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import nullcontext
from dataclasses import dataclass
from time import monotonic
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

import structlog
from croniter import croniter

from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.system_text import format_system_text
from nahida_bot.core.context import SessionContext, current_session
from nahida_bot.core.exec_runner import ExecOutcome, ExecRunner
from nahida_bot.core.exec_state import ExecProof
from nahida_bot.scheduler.fire import Action, FireContext, Stop, decide_script
from nahida_bot.core.task_runtime import deadline_scope
from nahida_bot.core.task_runtime.native_lane import SessionCapacityError
from nahida_bot.core.task_runtime.permits import Boundary, PermitPool, policy_watch
from nahida_bot.core.tool_scope import restrict_delegation
from nahida_bot.core.outbound import (
    ChannelAccessDenied,
    check_channel_access,
    outbound_payload,
    send_channel_message,
)
from nahida_bot.core.sentinel import normalize_reply_text
from nahida_bot.core.response_policy import is_failed_response, should_notify_error
from nahida_bot.db.repositories.coordination import CoordinationConflict
from nahida_bot.plugins.base import MessageContext, OutboundMessage
from nahida_bot.scheduler.models import CronJob, SchedulerConfig
from nahida_bot.scheduler.repository import CronRepository
from nahida_bot.scheduler.script_executor import (
    ScriptExecutionResult,
    execute_script,
    render_fallback_context,
)

if TYPE_CHECKING:
    from nahida_bot.core.channel_registry import ChannelRegistry
    from nahida_bot.core.events import EventBus
    from nahida_bot.core.router import MessageRouter
    from nahida_bot.core.session_runner import SessionRunner
    from nahida_bot.db.repositories.coordination import CoordinationStore
    from nahida_bot.db.repositories.sqlite_message_delivery_repo import (
        SQLiteMessageDeliveryStore,
    )
    from nahida_bot.identity.authorization import AuthorizationGate

logger = structlog.get_logger(__name__)

_CRON_TOOL_NAMES = frozenset(
    {"cron_create", "cron_update", "cron_list", "cron_cancel", "cron_delete"}
)
_DEFAULT_SCRIPT_TIMEOUT_SECONDS = 30
_CRON_SCOPE_PREFIX = "cron:"
_CRON_SCRIPT_KIND = "cron_script"
_CRON_AGENT_KIND = "cron_agent"
_RECEIPT_SCRIPT_OK = "script_ok"
_RECEIPT_FALLBACK_OK = "fallback_ok"
_RECEIPT_AGENT_OK = "agent_ok"


def _canonical_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def cron_occurrence_id(job: CronJob) -> str:
    """Return the stable key of one Cron occurrence.

    The key binds the job incarnation and schedule version to the original
    UTC due time. Claim timestamps and mutable dispatch parameters stay out of
    it: the same due occurrence reclaimed after a deferral or restart keeps
    this key, while editing the script or prompt at the same due time changes
    only the fingerprint and is rejected as a conflicting request.
    """
    payload = {
        "v": 1,
        "job_id": job.job_id,
        "created_at": job.created_at,
        "mode": job.mode,
        "fire_at": job.fire_at,
        "interval_seconds": job.interval_seconds,
        "cron_expression": job.cron_expression,
        "max_runs": job.max_runs,
        "scheduled_at": job.next_fire_at,
    }
    return _canonical_digest(payload)


def cron_occurrence_fingerprint(job: CronJob, *, kind: str) -> str:
    """Digest every request parameter of one Cron effect, never logging it."""
    payload = {
        "v": 1,
        "kind": kind,
        "operation_id": cron_occurrence_id(job),
        "job_id": job.job_id,
        "executor_type": job.executor_type,
        "platform": job.platform,
        "chat_id": job.chat_id,
        "session_key": job.session_key,
        "chat_type": job.chat_type,
        "workspace_id": job.workspace_id,
        "session_mode": job.session_mode,
        "session_name": job.session_name,
        "created_by_user_id": job.created_by_user_id,
        "created_from_session_id": job.created_from_session_id,
        "created_from_chat_address": job.created_from_chat_address,
        "sender_account_key": job.sender_account_key,
        "prompt": job.prompt,
        "timeout_seconds": job.timeout_seconds,
        "script_command": job.script_command,
        "script_working_dir": job.script_working_dir,
        "script_timeout_seconds": job.script_timeout_seconds,
    }
    return _canonical_digest(payload)


@dataclass(slots=True)
class _CronEffectSlot:
    """In-memory handle for one fresh occurrence attempt owned by this fire."""

    job_id: str
    kind: str
    scope: str
    operation_id: str
    fingerprint: str
    attempt_id: str
    fresh: bool
    state: str = ""
    receipt: str | None = None
    entered: bool = False
    resolved: bool = False
    release_failed: bool = False
    unknown: bool = False


@dataclass(slots=True)
class _CoordinatedFire(FireContext):
    effect: _CronEffectSlot | None = None


class _Unchanged(Enum):
    TIMEOUT = "unchanged"


class _ExecutionDeferred(Exception):
    """The script never started; this is not an Agent fallback condition."""


class _ExecutionBlocked(Exception):
    """Automatic retry or alternative execution would be unsafe."""


class SchedulerService:
    """In-process cron scheduler backed by SQLite.

    Uses a poll loop to check for due jobs, then fires them via
    the SessionRunner and sends responses through the originating channel.
    """

    def __init__(
        self,
        repo: CronRepository,
        *,
        runner: SessionRunner | None = None,
        channel_registry: ChannelRegistry | None = None,
        message_delivery_store: SQLiteMessageDeliveryStore | None = None,
        message_router: MessageRouter | None = None,
        event_bus: EventBus | None = None,
        system_prompt: str = "You are a helpful assistant.",
        app_name: str = "the assistant",
        config: SchedulerConfig | None = None,
        enable_silent_reply: bool = True,
        authorization: AuthorizationGate | None = None,
        exec_runner: ExecRunner | None = None,
        coordination_store: CoordinationStore | None = None,
        script_permits: PermitPool | None = None,
    ) -> None:
        self._repo = repo
        self._runner = runner
        self._channels = channel_registry
        self._message_delivery_store = message_delivery_store
        self._router = message_router
        self._event_bus = event_bus
        self._system_prompt = system_prompt
        self._app_name = app_name
        self._config = config or SchedulerConfig()
        self._enable_silent_reply = enable_silent_reply
        self._authorization = authorization
        self._exec_runner = exec_runner or ExecRunner()
        # Optional durable occurrence/effect owner. None preserves the legacy
        # claim-only behaviour exactly; when supplied, script and optional
        # Agent fallback share one occurrence effect so a reclaim after an
        # unconfirmed dispatch can never run the script or fallback again.
        self._coordination_store = coordination_store
        self._script_permits = script_permits
        self._admission_retries: dict[str, float] = {}
        # Optional callback: on_job_event("fired" | "failed", job_id, **kwargs)
        # Set by EventBroadcaster to push SSE events when jobs fire/fail.
        self.on_job_event: Any = None

        self._poll_task: asyncio.Task[None] | None = None
        self._memory_dream_task: asyncio.Task[None] | None = None
        self._memory_dream_next_at: datetime | None = None
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._owners: dict[str, asyncio.Task[Any]] = {}
        self._settlements: set[asyncio.Task[bool]] = set()
        self._running = False

    def wire_runtime(
        self,
        *,
        message_router: MessageRouter | None = None,
        message_delivery_store: SQLiteMessageDeliveryStore | None = None,
    ) -> None:
        """Wire late-bound runtime dependencies (called after plugins load)."""
        if message_router is not None:
            self._router = message_router
        if message_delivery_store is not None:
            self._message_delivery_store = message_delivery_store

    # ── Lifecycle ─────────────────────────────────────────

    async def start(self) -> None:
        """Start the scheduler poll loop."""
        if self._running:
            return

        # Resolve known outcomes while the old claims are still intact. In
        # particular a confirmed script must not be paused as an orphan.
        if self._coordination_store:
            for claimed in await self._repo.get_all_active_jobs():
                if claimed.claimed_at:
                    await self._settle_recovered(claimed, startup=True)

        # Release orphaned claims from previous crash
        released = await self._repo.release_stale_claims()
        if released:
            logger.info("scheduler.released_stale_claims", count=released)

        # Recover persisted active jobs
        active = await self._repo.get_all_active_jobs()
        if active:
            logger.info(
                "scheduler.recovered_jobs",
                count=len(active),
                jobs=[j.job_id for j in active],
            )

        self._running = True
        if self._config.memory_dreaming_enabled:
            self._memory_dream_next_at = datetime.now(UTC) + timedelta(
                seconds=self._config.memory_dreaming_initial_delay_seconds
            )
            logger.info(
                "scheduler.memory_dreaming_scheduled",
                next_at=self._memory_dream_next_at.isoformat(),
                interval_seconds=self._config.memory_dreaming_interval_seconds,
                model=self._config.memory_dreaming_model,
            )
        self._poll_task = asyncio.create_task(self._poll_loop())
        logger.info("scheduler.started")

    async def stop(self) -> None:
        """Stop the scheduler and wait for in-flight tasks."""
        if not self._running:
            return
        self._running = False

        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

        # Wait for in-flight fire tasks
        if self._active_tasks:
            graceful_timeout = min(self._config.job_timeout_seconds, 30.0)
            in_flight = set(self._active_tasks)
            done, pending = await asyncio.wait(in_flight, timeout=graceful_timeout)
            for task in done:
                if not task.cancelled():
                    task.exception()
            if pending:
                logger.warning(
                    "scheduler.stop_timeout",
                    pending=len(pending),
                    timeout=graceful_timeout,
                )
                for task in pending:
                    task.cancel()
                done_after_cancel, stuck = await asyncio.wait(pending, timeout=25.0)
                for task in done_after_cancel:
                    if not task.cancelled():
                        task.exception()
                if stuck:
                    logger.error(
                        "scheduler.stop_cancel_timeout",
                        pending=len(stuck),
                    )
            self._active_tasks.clear()

        if self._settlements:
            _, pending_writes = await asyncio.wait(self._settlements, timeout=15)
            if pending_writes:
                logger.error("scheduler.pending_settlements", count=len(pending_writes))
        logger.info("scheduler.stopped")

    # ── Public API ────────────────────────────────────────

    async def create_job(
        self,
        *,
        address: ChatAddress,
        prompt: str,
        mode: Literal["once", "interval", "cron"],
        fire_at: str | None = None,
        interval_seconds: int | None = None,
        cron_expression: str | None = None,
        max_runs: int | None = None,
        workspace_id: str | None = None,
        session_mode: Literal["main", "isolated", "fresh", "named"] = "main",
        session_name: str | None = None,
        executor_type: Literal["agent", "script_then_agent"] = "agent",
        script_command: str = "",
        script_working_dir: str = "",
        script_timeout_seconds: int = _DEFAULT_SCRIPT_TIMEOUT_SECONDS,
        timeout_seconds: int | None = None,
        created_by_user_id: str = "",
        created_from_session_id: str = "",
        created_from_chat_address: str = "",
        sender_account_key: str = "",
    ) -> CronJob:
        """Create and persist a new scheduled job at a typed address."""
        if not address.is_typed:
            raise ValueError("Cron jobs require a typed chat target")
        if session_mode not in {"main", "isolated", "fresh", "named"}:
            raise ValueError(
                "session_mode must be one of: main, isolated, fresh, named"
            )
        if session_mode == "named":
            if not session_name or not re.match(r"^[a-zA-Z0-9_-]+$", session_name):
                raise ValueError(
                    "session_name is required for session_mode='named' "
                    "and must contain only letters, digits, hyphens, and underscores"
                )
        now = datetime.now(UTC)
        job_id = uuid4().hex[:16]
        self._validate_prompt(prompt)
        self._validate_max_runs(max_runs)
        self._validate_timeout(timeout_seconds)
        (
            normalized_executor_type,
            normalized_script_command,
            normalized_script_working_dir,
            normalized_script_timeout,
        ) = self._normalize_executor_settings(
            executor_type=executor_type,
            script_command=script_command,
            script_working_dir=script_working_dir,
            script_timeout_seconds=script_timeout_seconds,
        )

        # Compute next_fire_at
        if mode == "once":
            if fire_at is None:
                raise ValueError("fire_at is required for mode='once'")
            next_fire_at = self._normalize_fire_at(fire_at, now=now)
            stored_cron = None
        elif mode == "interval":
            self._validate_interval(interval_seconds)
            assert interval_seconds is not None
            next_fire_at = (now + timedelta(seconds=interval_seconds)).isoformat()
            stored_cron = None
        elif mode == "cron":
            next_fire_at = self._validate_and_get_next_cron(cron_expression, now=now)
            stored_cron = cron_expression
        else:
            raise ValueError(f"Invalid mode: {mode}")

        job = CronJob(
            job_id=job_id,
            platform=address.channel,
            chat_id=address.target_id,
            session_key=address.chat_key,
            prompt=prompt,
            mode=mode,
            fire_at=next_fire_at if mode == "once" else None,
            interval_seconds=interval_seconds if mode == "interval" else None,
            cron_expression=stored_cron,
            max_runs=max_runs,
            run_count=0,
            is_active=True,
            created_at=now.isoformat(),
            next_fire_at=next_fire_at,
            last_fired_at=None,
            workspace_id=workspace_id,
            session_mode=session_mode,
            session_name=session_name if session_mode == "named" else None,
            chat_type=address.target_type,
            created_by_user_id=created_by_user_id,
            created_from_session_id=created_from_session_id,
            created_from_chat_address=created_from_chat_address,
            sender_account_key=sender_account_key,
            executor_type=normalized_executor_type,
            script_command=normalized_script_command,
            script_working_dir=normalized_script_working_dir,
            script_timeout_seconds=normalized_script_timeout,
            timeout_seconds=timeout_seconds,
        )

        await self._repo.insert_job_with_quota(
            job, max_per_chat=self._config.max_jobs_per_chat
        )
        logger.info(
            "scheduler.job_created",
            job_id=job_id,
            mode=mode,
            next_fire_at=next_fire_at,
            executor_type=normalized_executor_type,
        )
        return job

    async def update_job(
        self,
        job_id: str,
        *,
        prompt: str | None = None,
        mode: Literal["once", "interval", "cron"] | None = None,
        fire_at: str | None = None,
        interval_seconds: int | None = None,
        cron_expression: str | None = None,
        max_runs: int | None = None,
        session_mode: Literal["main", "isolated", "fresh", "named"] | None = None,
        session_name: str | None = None,
        executor_type: Literal["agent", "script_then_agent"] | None = None,
        script_command: str | None = None,
        script_working_dir: str | None = None,
        script_timeout_seconds: int | None = None,
        timeout_seconds: int | None | _Unchanged = _Unchanged.TIMEOUT,
    ) -> CronJob:
        """Update a scheduled job that is not currently running.

        Returns the updated job. Raises ValueError for invalid input and
        RuntimeError if the job is currently running.
        """
        existing = await self._repo.get_job(job_id)
        if existing is None:
            raise ValueError(f"Job '{job_id}' not found")
        if existing.claimed_at is not None:
            raise RuntimeError(f"Job '{job_id}' is currently running")

        now = datetime.now(UTC)
        new_prompt = prompt if prompt is not None else existing.prompt
        new_timeout = (
            existing.timeout_seconds
            if timeout_seconds is _Unchanged.TIMEOUT
            else timeout_seconds
        )
        self._validate_timeout(new_timeout)
        self._validate_prompt(new_prompt)
        new_session_mode, new_session_name = self._resolve_session_mode_update(
            existing,
            session_mode=session_mode,
            session_name=session_name,
        )
        (
            new_executor_type,
            new_script_command,
            new_script_working_dir,
            new_script_timeout,
        ) = self._normalize_executor_settings(
            executor_type=(
                executor_type if executor_type is not None else existing.executor_type
            ),
            script_command=(
                script_command
                if script_command is not None
                else existing.script_command
            ),
            script_working_dir=(
                script_working_dir
                if script_working_dir is not None
                else existing.script_working_dir
            ),
            script_timeout_seconds=(
                script_timeout_seconds
                if script_timeout_seconds is not None
                else existing.script_timeout_seconds
            ),
        )

        new_mode = mode or existing.mode
        mode_changed = mode is not None and mode != existing.mode
        self._validate_max_runs(max_runs)
        new_max_runs = max_runs if max_runs is not None else existing.max_runs

        if new_mode == "once":
            new_fire_at = fire_at if fire_at is not None else existing.fire_at
            if new_fire_at is None:
                raise ValueError("fire_at is required for mode='once'")
            new_interval_seconds = None
            new_cron_expression = None
            new_max_runs = None
            fire_at_changed = fire_at is not None and fire_at != existing.fire_at
            if existing.is_active or mode_changed or fire_at_changed:
                next_fire_at = self._normalize_fire_at(new_fire_at, now=now)
                stored_fire_at = next_fire_at
            else:
                next_fire_at = existing.next_fire_at
                stored_fire_at = existing.fire_at
        elif new_mode == "interval":
            new_interval_seconds = (
                interval_seconds
                if interval_seconds is not None
                else existing.interval_seconds
            )
            self._validate_interval(new_interval_seconds)
            assert new_interval_seconds is not None
            stored_fire_at = None
            new_cron_expression = None
            if existing.is_active and (interval_seconds is not None or mode_changed):
                next_fire_at = (
                    now + timedelta(seconds=new_interval_seconds)
                ).isoformat()
            elif not existing.is_active and (
                interval_seconds is not None or mode_changed
            ):
                next_fire_at = (
                    now + timedelta(seconds=new_interval_seconds)
                ).isoformat()
            else:
                next_fire_at = existing.next_fire_at
        elif new_mode == "cron":
            new_cron_expression = (
                cron_expression
                if cron_expression is not None
                else existing.cron_expression
            )
            stored_fire_at = None
            new_interval_seconds = None
            if existing.is_active or mode_changed or cron_expression is not None:
                next_fire_at = self._validate_and_get_next_cron(
                    new_cron_expression, now=now
                )
            else:
                next_fire_at = existing.next_fire_at
        else:
            raise ValueError(f"Invalid mode: {new_mode}")

        updated = await self._repo.update_job(
            job_id,
            prompt=new_prompt,
            mode=new_mode,
            fire_at=stored_fire_at,
            interval_seconds=new_interval_seconds,
            cron_expression=new_cron_expression,
            max_runs=new_max_runs,
            next_fire_at=next_fire_at,
            session_mode=new_session_mode,
            session_name=new_session_name,
            executor_type=new_executor_type,
            script_command=new_script_command,
            script_working_dir=new_script_working_dir,
            script_timeout_seconds=new_script_timeout,
            timeout_seconds=new_timeout,
        )
        if not updated:
            raise RuntimeError(f"Job '{job_id}' is currently running")

        job = await self._repo.get_job(job_id)
        if job is None:
            raise RuntimeError(f"Job '{job_id}' disappeared during update")
        logger.info(
            "scheduler.job_updated",
            job_id=job_id,
            mode=new_mode,
            executor_type=new_executor_type,
        )
        return job

    async def list_jobs(self, address: ChatAddress) -> list[CronJob]:
        """List active jobs for a specific chat.

        Returns typed jobs for the chat plus legacy jobs created before typed
        chat keys existed.
        """
        jobs: list[CronJob] = []
        seen: set[str] = set()

        if address.is_typed:
            for job in await self._repo.get_jobs_by_chat(
                address.chat_key, active_only=True
            ):
                jobs.append(job)
                seen.add(job.job_id)

        # Fallback to legacy key
        for job in await self._repo.get_jobs_by_chat(
            address.legacy_key, active_only=True
        ):
            if job.job_id not in seen:
                jobs.append(job)
        return jobs

    async def get_job(self, job_id: str) -> CronJob | None:
        """Look up a single job by ID."""
        return await self._repo.get_job(job_id)

    async def cancel_job(self, job_id: str) -> bool:
        """Cancel a job. Returns True if it was active and cancelled."""
        cancelled = await self._repo.cancel_job(job_id)
        if cancelled:
            owner = self._owners.get(job_id)
            if owner is not None and owner is not asyncio.current_task():
                owner.cancel()
            logger.info("scheduler.job_cancelled", job_id=job_id)
        return cancelled

    async def activate_job(self, job_id: str) -> CronJob:
        """Reactivate an inactive job using the next valid fire time."""
        existing = await self._repo.get_job(job_id)
        if existing is None:
            raise ValueError(f"Job '{job_id}' not found")
        if existing.is_active:
            raise RuntimeError(f"Job '{job_id}' is already active")
        if existing.claimed_at is not None:
            raise RuntimeError(f"Job '{job_id}' is currently running")

        next_fire_at = self._compute_activation_next_fire(
            existing,
            now=datetime.now(UTC),
        )
        activated = await self._repo.activate_job(
            job_id,
            next_fire_at=next_fire_at,
        )
        if not activated:
            raise RuntimeError(f"Job '{job_id}' is already active or currently running")

        job = await self._repo.get_job(job_id)
        if job is None:
            raise RuntimeError(f"Job '{job_id}' disappeared during activation")
        logger.info("scheduler.job_activated", job_id=job_id, mode=job.mode)
        return job

    async def delete_job(self, job_id: str) -> bool:
        """Permanently delete a job from persistence."""
        deleted = await self._repo.delete_job(job_id)
        if deleted:
            logger.info("scheduler.job_deleted", job_id=job_id)
        return deleted

    async def list_all_jobs(
        self,
        *,
        active: str = "all",
        limit: int = 100,
    ) -> list[CronJob]:
        """List all jobs across all chats.

        Unlike list_jobs(address), this returns every job in the system,
        useful for the admin WebUI.

        Args:
            active: "true" = active only, "false" = inactive only,
                    "all" = everything.
            limit: Maximum number of jobs to return.
        """
        return await self._repo.list_all_jobs(active=active, limit=limit)

    # ── Internal ──────────────────────────────────────────

    async def _poll_loop(self) -> None:
        """Background poll loop: check for due jobs and fire them."""
        try:
            while self._running:
                try:
                    available = self._config.max_concurrent_fires - len(
                        self._active_tasks
                    )
                    if available <= 0:
                        await asyncio.sleep(self._config.poll_interval_seconds)
                        continue

                    self._dispatch_memory_dreaming_if_due()

                    now_iso = datetime.now(UTC).isoformat()
                    self._admission_retries = {
                        job_id: until
                        for job_id, until in self._admission_retries.items()
                        if until > monotonic()
                    }
                    due_jobs = await self._repo.claim_due_jobs(
                        now_iso,
                        limit=available,
                        exclude_job_ids=tuple(
                            self._admission_retries.keys() | self._owners.keys()
                        ),
                    )

                    for job in due_jobs:
                        self._dispatch_fire(job)

                except Exception:
                    logger.exception("scheduler.poll_error")

                await asyncio.sleep(self._config.poll_interval_seconds)
        except asyncio.CancelledError:
            return

    def _dispatch_fire(self, job: CronJob) -> None:
        """Dispatch a fire task (non-blocking)."""
        task = asyncio.create_task(self._fire_job(job))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    def _dispatch_memory_dreaming_if_due(self) -> None:
        """Dispatch the internal memory dreaming job when its interval elapses."""
        if not self._config.memory_dreaming_enabled:
            return
        if self._memory_dream_task is not None and not self._memory_dream_task.done():
            return
        now = datetime.now(UTC)
        if self._memory_dream_next_at is None:
            self._memory_dream_next_at = now + timedelta(
                seconds=self._config.memory_dreaming_interval_seconds
            )
            return
        if now < self._memory_dream_next_at:
            return
        self._memory_dream_next_at = now + timedelta(
            seconds=self._config.memory_dreaming_interval_seconds
        )
        logger.debug(
            "scheduler.memory_dreaming_dispatch",
            next_at=self._memory_dream_next_at.isoformat(),
        )
        task = asyncio.create_task(self._run_memory_dreaming_safe())
        self._memory_dream_task = task
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    async def _run_memory_dreaming_safe(self) -> None:
        try:
            await self._run_memory_dreaming_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("scheduler.memory_dreaming_failed")

    async def _run_memory_dreaming_once(self) -> int:
        """Run one internal memory dreaming pass across recently active sessions."""
        if self._runner is None:
            return 0
        memory = self._runner.memory
        if memory is None:
            return 0
        repair = getattr(memory, "reconcile_vector_index", None)
        provider = getattr(self._runner, "memory_embedding_provider", None)
        index = getattr(self._runner, "memory_vector_index", None)
        if callable(repair) and provider is not None and index is not None:
            try:
                await cast(Any, repair)(provider, index, limit=100)
            except Exception as exc:
                logger.warning("scheduler.memory_index_repair_failed", error=str(exc))
        if self._runner.provider_manager is None:
            return 0

        pending_lister = getattr(memory, "list_sessions_pending_dream", None)
        if callable(pending_lister):
            sessions = await cast(Any, pending_lister)(
                limit=self._config.memory_dreaming_session_limit
            )
        else:
            sessions = await memory.list_sessions(
                limit=self._config.memory_dreaming_session_limit
            )
        logger.debug(
            "scheduler.memory_dreaming_run_start",
            session_count=len(sessions),
            session_limit=self._config.memory_dreaming_session_limit,
        )
        applied_total = 0
        processed_sessions = 0
        for session in sessions:
            try:
                applied = await self._dream_session(
                    session.session_id,
                    workspace_id=session.workspace_id,
                )
                if applied:
                    processed_sessions += 1
                applied_total += applied
            except Exception as exc:
                from nahida_bot.agent.memory.dreaming import dream_failure

                logger.warning(
                    "scheduler.memory_dreaming_session_failed",
                    session_id=session.session_id,
                    error=str(exc),
                )
                try:
                    await memory.update_session_meta(
                        session.session_id, dream_failure(str(exc))
                    )
                except Exception:
                    logger.exception("scheduler.memory_dreaming_retry_failed")
        logger.info(
            "scheduler.memory_dreaming_completed",
            applied=applied_total,
            processed_sessions=processed_sessions,
            scanned_sessions=len(sessions),
        )
        return applied_total

    async def _dream_session(
        self, session_id: str, *, workspace_id: str | None = None
    ) -> int:
        assert self._runner is not None
        memory = self._runner.memory
        if memory is None:
            return 0

        from nahida_bot.agent.providers.router import ModelRouter, RoutedModel

        router = self._runner.model_router
        candidates = (
            router.resolve_candidates_for_task(
                "memory_dreaming",
                explicit=self._config.memory_dreaming_model,
                default_spec="memory",
                fallback="session",
            )
            if isinstance(router, ModelRouter)
            else []
        )
        if not candidates:
            resolved = await self._resolve_memory_dream_provider(session_id)
            if resolved is None:
                from nahida_bot.agent.memory.dreaming import dream_failure

                await memory.update_session_meta(
                    session_id, dream_failure("No dreaming provider")
                )
                return 0
            candidates = [RoutedModel(*resolved)]

        if isinstance(router, ModelRouter):
            if not router.ready_candidates(candidates):
                # Leave untouched sessions pending, including their turn cursors.
                return 0
            provider = router.failover_provider(candidates, task="memory_dreaming")
        else:
            provider = candidates[0].slot.provider
        from nahida_bot.agent.memory.dreaming import MemoryDreamingService

        outcome = await MemoryDreamingService(
            memory, app_name=self._app_name
        ).run_session(
            session_id,
            provider=provider,
            model=candidates[0].model,
            workspace_id=workspace_id,
            turn_limit=self._config.memory_dreaming_recent_turn_limit,
        )
        if outcome.applied:
            await self._refresh_memory_embeddings()
        return outcome.applied

    async def _refresh_memory_embeddings(self) -> None:
        """Refresh durable memory embeddings after background dreaming changes."""
        if self._runner is None:
            return
        memory = self._runner.memory
        provider = self._runner.memory_embedding_provider
        if memory is None or provider is None:
            return
        embed_items = getattr(memory, "embed_items_all_scopes", None) or getattr(
            memory, "embed_items", None
        )
        if not callable(embed_items):
            return
        try:
            count = await cast(Any, embed_items)(
                provider,
                vector_index=self._runner.memory_vector_index,
            )
            logger.debug("scheduler.memory_embeddings_refreshed", count=count)
        except Exception as exc:
            logger.warning("scheduler.memory_embedding_failed", error=str(exc))

    async def _resolve_memory_dream_provider(
        self, session_id: str
    ) -> tuple[Any, str | None, str] | None:
        """Resolve provider/model for memory dreaming via ModelRouter."""
        if self._runner is None:
            return None

        router = self._runner.model_router
        if router is not None:
            result = router.resolve_for_task(
                "memory_dreaming",
                explicit=self._config.memory_dreaming_model,
                default_spec="memory",
                fallback="session",
            )
            if result is not None:
                return (result.slot, result.model, result.reason)

        # Fallback to session provider
        if self._runner.provider_manager is None:
            return None
        provider_slot, selected_model = await self._runner.resolve_provider_for_session(
            session_id
        )
        if provider_slot is None:
            return None
        return provider_slot, selected_model, "session_provider"

    async def _fire_job(self, job: CronJob) -> None:
        """Own one fire through its durable disposition, including shutdown."""
        current = asyncio.current_task()
        assert current is not None
        if job.job_id in self._owners:
            return
        self._owners[job.job_id] = current
        try:
            await self._drive_fire(job)
        finally:
            self._owners.pop(job.job_id, None)

    async def _drive_fire(self, job: CronJob) -> None:
        from nahida_bot.identity.authorization import (
            ActionDenied,
            NotAuthorized,
            NotInChatScope,
        )

        timeout = (
            job.timeout_seconds
            if job.timeout_seconds is not None
            else self._config.job_timeout_seconds
        )
        fire = _CoordinatedFire()
        if await self._skip_if_stale(job):
            return
        action, reason = Action.COMPLETE, ""
        event_error: str | None = None
        cancelled = None
        try:
            with deadline_scope(timeout):
                operation = (
                    self._execute_fire(job, fire)
                    if self._coordination_store is not None
                    or job.executor_type == "script_then_agent"
                    else self._execute_fire(job)
                )
                await asyncio.wait_for(operation, timeout=timeout)
        except ChannelAccessDenied:
            action, reason = Action.BLOCK, "chat_access_denied"
        except (ActionDenied, NotAuthorized, NotInChatScope) as exc:
            action, reason = Action.BLOCK, getattr(exc, "code", "authorization_denied")
        except _ExecutionBlocked as exc:
            action, reason = Action.BLOCK, str(exc)
        except _ExecutionDeferred as exc:
            action, reason = Action.DEFER, str(exc)
        except TimeoutError:
            action = fire.interrupted(Stop.JOB_DEADLINE)
            reason = (
                "timeout" if action is Action.FAIL_BEFORE_START else "script_deadline"
            )
        except asyncio.CancelledError as exc:
            cancelled = exc
            action = fire.interrupted(Stop.CANCEL)
            reason = "cancelled" if action is Action.DEFER else "script_interrupted"
        except Exception as exc:
            logger.exception("scheduler.fire_error", job_id=job.job_id)
            event_error = str(exc)
            if fire.fallback or fire.attempt.snapshot().may_have_run:
                action, reason = Action.REVIEW, "script_result_uncertain"
            else:
                action, reason = (
                    Action.FAIL_BEFORE_START,
                    f"{type(exc).__name__}: {exc}",
                )

        # Resolve this occurrence's effect before the job itself is settled.
        # A fresh attempt that could not be confirmed must never look like a
        # retryable non-start: release only a proven unstarted attempt, and
        # otherwise freeze the job for reconciliation instead of re-running it.
        slot = fire.effect
        if slot is not None:
            if not slot.resolved:
                await self._mark_cron_effect_unknown(job, slot)
            if action is not Action.COMPLETE:
                if slot.release_failed:
                    action, reason = Action.BLOCK, "occurrence_release_unconfirmed"
                elif action not in (Action.REVIEW, Action.BLOCK) and (
                    slot.unknown or not slot.resolved
                ):
                    action, reason = Action.REVIEW, "occurrence_effect_unconfirmed"

        # No code here restarts the operation. Only the short database task
        # survives cancellation, never a fallback, notification or delivery.
        try:
            changed = await self._settle_fire(job, action, reason)
            if not changed:
                return
            if action is Action.COMPLETE:
                if self.on_job_event is not None:
                    await self.on_job_event("fired", job.job_id, success=True)
            elif cancelled is not None:
                if self.on_job_event is not None:
                    await self.on_job_event(
                        "interrupted", job.job_id, success=False, error=reason
                    )
            elif action is Action.DEFER:
                self._admission_retries[job.job_id] = monotonic() + min(
                    self._config.failure_retry_seconds, 30
                )
                log = (
                    logger.warning if reason == "execution_unavailable" else logger.info
                )
                log("scheduler.fire_deferred", job_id=job.job_id, reason=reason)
                if self.on_job_event is not None:
                    await self.on_job_event("deferred", job.job_id, reason=reason)
            elif action in (Action.REVIEW, Action.BLOCK):
                logger.warning(
                    "scheduler.fire_blocked", job_id=job.job_id, reason=reason
                )
                if self.on_job_event is not None:
                    await self.on_job_event(
                        "blocked", job.job_id, success=False, error=reason
                    )
            else:
                if reason == "timeout":
                    await self._send_error(job, "Timed out", timeout=timeout)
                else:
                    await self._send_error(job, "Failed")
                if self.on_job_event is not None:
                    await self.on_job_event(
                        "failed",
                        job.job_id,
                        success=False,
                        error=event_error if event_error is not None else reason,
                    )
        finally:
            if cancelled is not None:
                raise cancelled

    async def _settle_fire(self, job: CronJob, action: Action, reason: str) -> bool:
        if action is Action.COMPLETE:
            now = datetime.now(UTC).isoformat()
            write = self._repo.complete_fire(
                job, next_fire_at=self._compute_next_fire(job, now), fired_at=now
            )
        elif action is Action.DEFER:
            write = self._repo.release_claim(job)
        elif action in (Action.REVIEW, Action.BLOCK):
            write = self._repo.block_fire(job, reason)
        else:
            assert action is Action.FAIL_BEFORE_START
            write = self._mark_failed(job, reason)
        task = asyncio.create_task(write, name=f"settle:{job.job_id}")
        self._settlements.add(task)
        task.add_done_callback(self._settlement_done)
        loop = asyncio.get_running_loop()
        until = loop.time() + 15
        interrupted = None
        while not task.done():
            try:
                if loop.time() >= until:
                    logger.error("scheduler.settlement_pending", job_id=job.job_id)
                    break
                await asyncio.wait({task}, timeout=until - loop.time())
            except asyncio.CancelledError as exc:
                interrupted = interrupted or exc
        if interrupted is not None:
            raise interrupted
        if not task.done():
            return False
        if task.cancelled() or task.exception() is not None:
            # An error after commit is possible. Read back only, never redo
            # the UPDATE or execute the operation a second time.
            try:
                saved = await self._repo.get_job(job.job_id)
            except Exception:
                logger.error("scheduler.settlement_read_failed", job_id=job.job_id)
            else:
                logger.warning(
                    "scheduler.settlement_recheck",
                    job_id=job.job_id,
                    still_claimed=bool(saved and saved.claimed_at == job.claimed_at),
                    active=bool(saved and saved.is_active),
                )
            return False
        return task.result()

    def _settlement_done(self, task: asyncio.Task[bool]) -> None:
        self._settlements.discard(task)
        if task.cancelled() or task.exception() is not None:
            logger.error("scheduler.settlement_failed", task=task.get_name())

    # ── Durable occurrence effects ────────────────────────

    async def _claim_cron_effect(
        self, job: CronJob, *, kind: str
    ) -> _CronEffectSlot | None:
        """Ask the optional coordination store whether this occurrence may run.

        Only a fresh record authorizes dispatch. Any failure to obtain a
        definitive fresh result is a block, never a fallback to the legacy
        claim-only path.
        """
        store = self._coordination_store
        if store is None:
            return None
        scope = f"{_CRON_SCOPE_PREFIX}{job.job_id}"
        operation_id = cron_occurrence_id(job)
        fingerprint = cron_occurrence_fingerprint(job, kind=kind)
        try:
            record = await store.begin_effect(
                scope=scope,
                operation_id=operation_id,
                kind=kind,
                fingerprint=fingerprint,
            )
        except Exception as exc:
            conflict = isinstance(exc, CoordinationConflict)
            logger.error(
                "scheduler.cron_effect_begin_failed",
                job_id=job.job_id,
                operation_id=operation_id,
                kind=kind,
                error_type=type(exc).__name__,
            )
            raise _ExecutionBlocked(
                "occurrence_effect_conflict"
                if conflict
                else "occurrence_effect_unavailable"
            ) from exc
        slot = _CronEffectSlot(
            job_id=job.job_id,
            kind=kind,
            scope=scope,
            operation_id=operation_id,
            fingerprint=fingerprint,
            attempt_id=record.attempt_id or "",
            fresh=record.fresh,
            state=record.state,
            receipt=record.receipt,
        )
        if slot.fresh and (not slot.attempt_id or slot.state != "dispatching"):
            raise _ExecutionBlocked("occurrence_effect_unavailable")
        return slot

    def _recover_existing_effect(self, job: CronJob, slot: _CronEffectSlot) -> bool:
        """Return True only when a confirmed occurrence can be finalized."""
        if slot.state == "confirmed":
            logger.info(
                "scheduler.cron_effect_already_confirmed",
                job_id=job.job_id,
                operation_id=slot.operation_id,
                kind=slot.kind,
                receipt=slot.receipt,
            )
            return True
        logger.warning(
            "scheduler.cron_effect_reclaim_blocked",
            job_id=job.job_id,
            operation_id=slot.operation_id,
            kind=slot.kind,
            state=slot.state or "unknown",
        )
        raise _ExecutionBlocked(f"occurrence_effect_{slot.state or 'unknown'}")

    async def _confirm_cron_effect(
        self, job: CronJob, slot: _CronEffectSlot, receipt: str
    ) -> None:
        store = self._coordination_store
        assert store is not None
        try:
            await store.confirm_effect(
                scope=slot.scope,
                operation_id=slot.operation_id,
                fingerprint=slot.fingerprint,
                receipt=receipt,
                attempt_id=slot.attempt_id,
            )
        except Exception as exc:
            logger.error(
                "scheduler.cron_effect_confirm_failed",
                job_id=job.job_id,
                operation_id=slot.operation_id,
                kind=slot.kind,
                receipt=receipt,
                error_type=type(exc).__name__,
            )
            raise
        slot.resolved = True
        slot.unknown = False
        slot.state = "confirmed"
        slot.receipt = receipt

    async def _mark_cron_effect_unknown(
        self, job: CronJob, slot: _CronEffectSlot
    ) -> None:
        store = self._coordination_store
        if store is None or slot.resolved:
            return
        try:
            await store.unknown_effect(
                scope=slot.scope,
                operation_id=slot.operation_id,
                fingerprint=slot.fingerprint,
                attempt_id=slot.attempt_id,
            )
        except Exception as exc:
            logger.error(
                "scheduler.cron_effect_unknown_failed",
                job_id=job.job_id,
                operation_id=slot.operation_id,
                kind=slot.kind,
                error_type=type(exc).__name__,
            )
            return
        slot.resolved = True
        slot.unknown = True
        slot.state = "unknown"

    async def _abort_cron_effect(self, job: CronJob, slot: _CronEffectSlot) -> bool:
        """Release this exact attempt only when the action provably never ran."""
        store = self._coordination_store
        if store is None:
            return True
        try:
            released = await store.abort_unstarted(
                scope=slot.scope,
                operation_id=slot.operation_id,
                fingerprint=slot.fingerprint,
                attempt_id=slot.attempt_id,
            )
        except Exception as exc:
            logger.error(
                "scheduler.cron_effect_abort_failed",
                job_id=job.job_id,
                operation_id=slot.operation_id,
                kind=slot.kind,
                error_type=type(exc).__name__,
            )
            return False
        if not released:
            logger.warning(
                "scheduler.cron_effect_abort_rejected",
                job_id=job.job_id,
                operation_id=slot.operation_id,
                kind=slot.kind,
            )
            return False
        slot.resolved = True
        slot.unknown = False
        slot.state = "unstarted"
        return True

    async def _resolve_effect_failure(
        self,
        job: CronJob,
        fire: FireContext,
        slot: _CronEffectSlot,
        exc: BaseException,
    ) -> None:
        """Release only proven non-starts; everything else stays frozen."""
        if slot.kind == _CRON_AGENT_KIND:
            if slot.entered:
                await self._mark_cron_effect_unknown(job, slot)
                return
            if not await self._abort_cron_effect(job, slot):
                slot.release_failed = True
                slot.resolved = True
            return
        try:
            snapshot = fire.attempt.snapshot()
            may_have_run = snapshot.may_have_run or fire.fallback
        except Exception:
            may_have_run = True
        if isinstance(exc, _ExecutionDeferred):
            if not await self._abort_cron_effect(job, slot):
                slot.release_failed = True
                slot.resolved = True
                raise _ExecutionBlocked("occurrence_release_unconfirmed") from exc
            return
        if not may_have_run:
            # Existing cancel/timeout/rejection disposition stays in charge;
            # only the proven-unstarted effect record is released.
            if not await self._abort_cron_effect(job, slot):
                slot.release_failed = True
                slot.resolved = True
            return
        await self._mark_cron_effect_unknown(job, slot)

    async def _skip_if_stale(self, job: CronJob) -> bool:
        """Skip a claimed occurrence that came due too long ago.

        After downtime or a stalled event loop every overdue job becomes due
        at once; firing them would replay hours-old reminders into the chat.
        A stale ``once`` job is retired, a recurring job is re-armed to its
        next occurrence from now. Returns True when the fire was skipped.
        """
        threshold = self._config.max_fire_lateness_seconds
        if threshold <= 0:
            return False
        try:
            due_at = datetime.fromisoformat(job.next_fire_at)
        except (TypeError, ValueError):
            return False
        if due_at.tzinfo is None:
            due_at = due_at.replace(tzinfo=UTC)
        now = datetime.now(UTC)
        lateness = (now - due_at).total_seconds()
        if lateness <= threshold:
            return False

        # The outage may have started *after* dispatch. Do not overwrite a
        # known success with a skip or re-arm an uncertain occurrence.
        if self._coordination_store and await self._settle_recovered(job):
            return True
        rearm_at = self._compute_stale_rearm(job, now)
        await self._repo.skip_stale_fire(
            job,
            next_fire_at=rearm_at,
            skipped_at=now.isoformat(),
        )
        logger.warning(
            "scheduler.stale_fire_skipped",
            job_id=job.job_id,
            mode=job.mode,
            due_at=job.next_fire_at,
            lateness_seconds=round(lateness),
            threshold_seconds=threshold,
            rearmed_to=rearm_at,
            retired=rearm_at is None,
        )
        if self.on_job_event is not None:
            await self.on_job_event(
                "skipped",
                job.job_id,
                lateness_seconds=round(lateness),
                retired=rearm_at is None,
            )
        return True

    async def _settle_recovered(self, job: CronJob, *, startup: bool = False) -> bool:
        """Read evidence only. Never issue an attempt for a stale job."""
        store = self._coordination_store
        assert store is not None
        kind = (
            _CRON_SCRIPT_KIND
            if job.executor_type == "script_then_agent"
            else _CRON_AGENT_KIND
        )
        action = Action.BLOCK
        try:
            record = await store.get_effect(
                scope=f"{_CRON_SCOPE_PREFIX}{job.job_id}",
                operation_id=cron_occurrence_id(job),
                fingerprint=cron_occurrence_fingerprint(job, kind=kind),
                include_unstarted=startup,
            )
        except CoordinationConflict:
            reason = "occurrence_effect_conflict"
        except Exception:
            reason = "occurrence_effect_unavailable"
        else:
            if record is None:
                return False
            if record.state == "unstarted":
                # Crash between abort_unstarted and release_claim. Preserve the
                # original due time. An orphan without this proof stays fenced.
                await self._settle_fire(job, Action.DEFER, "unstarted")
                return True
            if record.state == "confirmed":
                action, reason = Action.COMPLETE, ""
            else:
                reason = f"occurrence_effect_{record.state}"
        if await self._settle_fire(job, action, reason) and self.on_job_event:
            if action is Action.COMPLETE:
                await self.on_job_event("fired", job.job_id, success=True)
            else:
                await self.on_job_event(
                    "blocked", job.job_id, success=False, error=reason
                )
        return True

    @staticmethod
    def _compute_stale_rearm(job: CronJob, now: datetime) -> str | None:
        """Next fire time after skipping a stale occurrence; None retires."""
        if job.mode == "interval":
            if job.interval_seconds is None:
                return None
            return (now + timedelta(seconds=job.interval_seconds)).isoformat()
        if job.mode == "cron":
            if not job.cron_expression:
                return None
            return croniter(job.cron_expression, now).get_next(datetime).isoformat()
        # A one-shot has nothing later to re-arm to.
        return None

    def _compute_next_fire(self, job: CronJob, now_iso: str) -> str | None:
        """Compute the next fire time after marking fired. None = done."""
        if job.mode == "once":
            return None  # One-shot: done after first fire

        new_run_count = job.run_count + 1
        if job.max_runs is not None and new_run_count >= job.max_runs:
            return None  # Reached max runs

        if job.mode == "interval":
            if job.interval_seconds is None:
                return None
            now = datetime.fromisoformat(now_iso)
            return (now + timedelta(seconds=job.interval_seconds)).isoformat()

        if job.mode == "cron":
            if not job.cron_expression:
                return None
            now = datetime.fromisoformat(now_iso)
            cron = croniter(job.cron_expression, now)
            return cron.get_next(datetime).isoformat()

        return None

    def _compute_activation_next_fire(self, job: CronJob, *, now: datetime) -> str:
        if job.max_runs is not None and job.run_count >= job.max_runs:
            raise ValueError(
                "max_runs has already been reached; increase max_runs before activation"
            )

        if job.mode == "once":
            if not job.fire_at:
                raise ValueError("fire_at is required before activation")
            return self._normalize_fire_at(job.fire_at, now=now)

        if job.mode == "interval":
            self._validate_interval(job.interval_seconds)
            assert job.interval_seconds is not None
            return (now + timedelta(seconds=job.interval_seconds)).isoformat()

        if job.mode == "cron":
            return self._validate_and_get_next_cron(job.cron_expression, now=now)

        raise ValueError(f"Invalid mode: {job.mode}")

    @staticmethod
    def _resolve_session_mode_update(
        existing: CronJob,
        *,
        session_mode: Literal["main", "isolated", "fresh", "named"] | None,
        session_name: str | None,
    ) -> tuple[Literal["main", "isolated", "fresh", "named"], str | None]:
        new_mode = session_mode or existing.session_mode
        if new_mode not in {"main", "isolated", "fresh", "named"}:
            raise ValueError(
                "session_mode must be one of: main, isolated, fresh, named"
            )

        if new_mode != "named":
            return new_mode, None

        new_name = session_name if session_name is not None else existing.session_name
        if not new_name or not re.match(r"^[a-zA-Z0-9_-]+$", new_name):
            raise ValueError(
                "session_name is required for session_mode='named' "
                "and must contain only letters, digits, hyphens, and underscores"
            )
        return new_mode, new_name

    async def _mark_failed(self, job: CronJob, error: str) -> bool:
        next_failure_count = job.failure_count + 1
        deactivate = next_failure_count >= self._config.max_consecutive_failures
        retry_at = (
            datetime.now(UTC) + timedelta(seconds=self._config.failure_retry_seconds)
        ).isoformat()
        return await self._repo.mark_failed(
            job,
            retry_at=retry_at,
            error=error,
            deactivate=deactivate,
        )

    @staticmethod
    def _validate_timeout(value: int | None) -> None:
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError("timeout_seconds must be a positive integer or null")

    async def _execute_fire(
        self, job: CronJob, fire: FireContext | None = None
    ) -> None:
        """Execute a job through its configured executor."""
        address = ChatAddress.from_inbound(
            job.platform, job.chat_id, chat_type=job.chat_type
        )
        check_channel_access(self._channels, address)
        if job.created_from_chat_address:
            check_channel_access(
                self._channels, ChatAddress.parse(job.created_from_chat_address)
            )
        script_result: ScriptExecutionResult | None = None
        fire = fire or FireContext()
        effect: _CronEffectSlot | None = None
        try:
            if job.executor_type == "script_then_agent":

                def script_binding() -> Boundary:
                    return Boundary(
                        "cron_script",
                        job.sender_account_key,
                        job.session_key,
                        cron_occurrence_fingerprint(job, kind=_CRON_SCRIPT_KIND),
                        "scheduler",
                        1,
                        requires_identity=True,
                    )

                pool = self._script_permits
                if pool is not None and (
                    not job.sender_account_key or self._authorization is None
                ):
                    raise _ExecutionBlocked("missing_script_authority")
                approved = script_binding() if pool is not None else None
                authorized = (
                    policy_watch(
                        lambda: self._authorization,
                        job.sender_account_key,
                        job.session_key,
                    )
                    if pool
                    else None
                )
                if self._authorization is not None:
                    # Re-evaluate current policy on every fire, including revocations.
                    # A denial blocks this job without an alternate execution route.
                    await self._authorization.authorize_call(
                        "exec",
                        job.sender_account_key,
                        {
                            "command": job.script_command,
                            "working_dir": job.script_working_dir,
                        },
                        chat_address=job.session_key,
                        user_request=job.prompt,
                        tool_description="Execute this scheduled host shell command.",
                    )
                effect = await self._claim_cron_effect(job, kind=_CRON_SCRIPT_KIND)
                if effect is not None and not effect.fresh:
                    if self._recover_existing_effect(job, effect):
                        return
                if isinstance(fire, _CoordinatedFire):
                    fire.effect = effect
                if pool is not None:
                    # Claiming the operation may have yielded to a channel reload.
                    check_channel_access(self._channels, address)
                    if job.created_from_chat_address:
                        check_channel_access(
                            self._channels,
                            ChatAddress.parse(job.created_from_chat_address),
                        )
                if authorized and not authorized():
                    raise _ExecutionBlocked("script_authority_changed")
                with (
                    approved.consume(pool, script_binding())
                    if approved and pool
                    else nullcontext()
                ):
                    script_result = await execute_script(
                        job, exec_runner=self._exec_runner, attempt=fire.attempt
                    )
                snapshot = fire.attempt.snapshot()
                proof = snapshot.proof
                if snapshot.result is None:
                    # Legacy in-process implementations may only return a result.
                    proof = {
                        ExecOutcome.SUCCEEDED: ExecProof.SUCCEEDED,
                        ExecOutcome.FAILED: ExecProof.FAILED,
                        ExecOutcome.INDETERMINATE: ExecProof.DISPATCHED,
                    }.get(script_result.outcome, ExecProof.LOCAL)
                decision = decide_script(
                    proof,
                    cleanup_confirmed=script_result.cleanup_succeeded is not False,
                    refusal=script_result.outcome,
                    stop=Stop.NONE,
                    fallback_allowed=True,  # explicit script_then_agent mode
                )
                if decision is Action.DEFER:
                    raise _ExecutionDeferred(script_result.termination_reason)
                if decision is Action.COMPLETE:
                    if effect is not None:
                        await self._confirm_cron_effect(job, effect, _RECEIPT_SCRIPT_OK)
                    logger.info(
                        "scheduler.script_succeeded",
                        job_id=job.job_id,
                        return_code=script_result.return_code,
                        duration_seconds=round(script_result.duration_seconds, 3),
                    )
                    return
                if decision is not Action.FALLBACK_ONCE:
                    raise _ExecutionBlocked(
                        f"script_{script_result.outcome.value}: "
                        f"{script_result.termination_reason}"
                    )
                fire.fallback = True
                logger.warning(
                    "scheduler.script_fallback",
                    job_id=job.job_id,
                    termination_reason=script_result.termination_reason,
                    return_code=script_result.return_code,
                    timed_out=script_result.timed_out,
                    spawn_failed=bool(script_result.spawn_error),
                    duration_seconds=round(script_result.duration_seconds, 3),
                )
            elif job.executor_type == "agent":
                effect = await self._claim_cron_effect(job, kind=_CRON_AGENT_KIND)
                if effect is not None and not effect.fresh:
                    if self._recover_existing_effect(job, effect):
                        return
                if isinstance(fire, _CoordinatedFire):
                    fire.effect = effect
            else:
                raise ValueError(f"Invalid cron executor_type: {job.executor_type}")

            if effect is not None:
                effect.entered = True
            try:
                await self._execute_agent_fire(job, script_result=script_result)
            except SessionCapacityError as exc:
                # A script may already have run before its Agent fallback.
                if script_result is not None:
                    raise
                if effect is not None:
                    effect.entered = False
                raise _ExecutionDeferred("session_capacity") from exc
            if effect is not None:
                await self._confirm_cron_effect(
                    job,
                    effect,
                    _RECEIPT_FALLBACK_OK
                    if script_result is not None
                    else _RECEIPT_AGENT_OK,
                )
        except BaseException as exc:
            if effect is not None and effect.fresh:
                await self._resolve_effect_failure(job, fire, effect, exc)
            raise

    async def _execute_agent_fire(
        self,
        job: CronJob,
        *,
        script_result: ScriptExecutionResult | None = None,
    ) -> None:
        """Run the Agent executor and send its response."""
        if self._runner is None or not self._runner.has_agent:
            raise RuntimeError("Scheduler Agent executor is not available")

        address = ChatAddress.from_inbound(
            job.platform,
            job.chat_id,
            chat_type=job.chat_type,
        )

        # Resolve session_id based on session_mode
        if job.session_mode == "isolated":
            session_id = f"{job.session_key}:cron:{job.job_id}"
        elif job.session_mode == "fresh":
            session_id = f"{job.session_key}:cron:{job.job_id}:fire:{job.run_count + 1}"
        elif job.session_mode == "named":
            session_id = f"{job.session_key}:cron:{job.session_name}"
        else:
            if job.created_from_session_id:
                session_id = job.created_from_session_id
            else:
                session_id = job.session_key
                if self._router is not None:
                    session_id = self._router.get_active_session_id(address)

        message_context = MessageContext(
            timestamp=datetime.now(UTC).timestamp(),
            channel=address.channel,
            chat_type=address.target_type,
            chat_id=address.target_id,
            sender_id=job.created_by_user_id or "scheduler",
            sender_display_name=job.created_by_user_id or "scheduler",
            sender_role_tags=("cron",),
            extra_tags=("cron_trigger", job.job_id),
        )

        # Set session context for tool handlers
        ctx_token = current_session.set(
            SessionContext(
                platform=job.platform,
                chat_id=job.chat_id,
                session_id=session_id,
                workspace_id=job.workspace_id,
                chat_address=address,
                user_id=job.created_by_user_id,
                sender_display_name=job.created_by_user_id or "scheduler",
                # TODO(authz): see matching TODO in _tool_cron_create.
                # The cron job's permission set is determined by whichever
                # identity created it — for group-chat auto-join scenarios
                # this may need a more deliberate owner-assignment policy.
                sender_account_key=job.sender_account_key,
                conversation_id=job.created_from_session_id or job.session_key,
                origin="cron_trigger",
            )
        )
        try:
            await self._do_fire(
                job,
                session_id,
                address,
                message_context,
                script_result=script_result,
            )
        finally:
            current_session.reset(ctx_token)

    async def _do_fire(
        self,
        job: CronJob,
        session_id: str,
        address: ChatAddress,
        message_context: MessageContext,
        *,
        script_result: ScriptExecutionResult | None = None,
    ) -> None:
        """The actual agent execution + response delivery."""
        assert self._runner is not None  # guarded by _execute_fire
        # Cover plugin delegations outside a model tool batch as well.
        with restrict_delegation(denylist=_CRON_TOOL_NAMES) as scope:
            result = await self._runner.run(
                user_message=job.prompt,
                session_id=session_id,
                system_prompt=self._system_prompt,
                workspace_id=job.workspace_id,
                message_context=message_context,
                tool_filter=scope.denylist,
                source_tag="cron_trigger",
                ephemeral_context=(
                    render_fallback_context(job, script_result)
                    if script_result is not None
                    else ""
                ),
            )

        # Send response via channel
        if self._coordination_store and result.terminal_state != "completed":
            raise _ExecutionBlocked("occurrence_effect_unconfirmed")
        if is_failed_response(result.terminal_state, result.error):
            raise RuntimeError(
                f"Agent run {result.terminal_state or 'failed'}: "
                f"{result.error or result.terminal_reason}"
            )
        normalized = normalize_reply_text(
            result.final_response, enable_silent_reply=self._enable_silent_reply
        )
        response_text = normalized.text
        sentinel_action = normalized.action
        sentinel_suppressed = bool(sentinel_action and not response_text)
        if sentinel_action:
            logger.debug(
                "scheduler.sentinel_detected",
                job_id=job.job_id,
                action=sentinel_action,
                suppressed=sentinel_suppressed,
            )

        if response_text:
            outbound = OutboundMessage(
                text=response_text, extra={"chat_address": address.chat_key}
            )
            message_id = await send_channel_message(
                self._channels,
                job.platform,
                address.target_id,
                outbound,
                event_bus=self._event_bus,
                source="scheduler",
                payload=outbound_payload(
                    address.target_id, job.platform, outbound, notification=True
                ),
            )
            await self._record_delivery(
                job=job,
                address=address,
                session_id=session_id,
                text=response_text,
                source="scheduler_cron",
                delivery_mode="cron_final",
                message_id=message_id,
                metadata={
                    "job_id": job.job_id,
                    "session_id": session_id,
                    "session_mode": job.session_mode,
                    "sentinel_action": sentinel_action,
                    "sentinel_suppressed": sentinel_suppressed,
                    "script_fallback_used": script_result is not None,
                    "script_return_code": (
                        script_result.return_code if script_result is not None else None
                    ),
                },
            )

        logger.info(
            "scheduler.fired",
            job_id=job.job_id,
            session_id=session_id,
            response_len=len(result.final_response),
            script_fallback_used=script_result is not None,
        )

    async def _send_error(
        self, job: CronJob, message: str, *, timeout: float | None = None
    ) -> None:
        """Identify the failed job and explain whether it will retry."""
        if not await should_notify_error(
            getattr(self._runner, "memory", None),
            job.created_from_session_id or job.session_key,
            trigger_kind="cron_trigger",
        ):
            return
        failures = job.failure_count + 1
        maximum = self._config.max_consecutive_failures
        next_action = (
            "Disabled after repeated failures."
            if failures >= maximum
            else f"Retry in {self._config.failure_retry_seconds} s."
        )
        fields = [("Task", job.job_id), ("Request", job.prompt)]
        if timeout is not None:
            fields.append(("Timeout", f"{timeout:g} s"))
        fields.extend((("Failures", f"{failures}/{maximum}"), ("Next", next_action)))
        text = format_system_text("Scheduler", message, fields=fields)
        await self._publish_notification(
            job,
            session_id=job.created_from_session_id,
            text=text,
            level="error",
        )
        if self._channels is None:
            return
        address = ChatAddress.from_inbound(
            job.platform,
            job.chat_id,
            chat_type=job.chat_type,
        )
        channel = self._channels.get(job.platform)
        if channel is not None:
            try:
                outbound = OutboundMessage(
                    text=text, extra={"chat_address": address.chat_key}
                )
                message_id = await send_channel_message(
                    self._channels,
                    job.platform,
                    address.target_id,
                    outbound,
                    event_bus=self._event_bus,
                    source="scheduler",
                    payload=outbound_payload(
                        address.target_id, job.platform, outbound, notification=True
                    ),
                )
                await self._record_delivery(
                    job=job,
                    address=address,
                    session_id=job.created_from_session_id,
                    text=text,
                    source="scheduler_cron",
                    delivery_mode="cron_error",
                    message_id=message_id,
                    metadata={
                        "job_id": job.job_id,
                        "session_id": job.created_from_session_id,
                        "session_mode": job.session_mode,
                    },
                )
            except Exception:
                logger.exception("scheduler.send_error_failed", job_id=job.job_id)

    async def _publish_notification(
        self,
        job: CronJob,
        *,
        session_id: str,
        text: str,
        level: Literal["reminder", "error"],
    ) -> None:
        if self._event_bus is None or not job.created_from_session_id or not text:
            return
        from nahida_bot.core.events import (
            SchedulerNotification,
            SchedulerNotificationPayload,
        )

        await self._event_bus.publish(
            SchedulerNotification(
                payload=SchedulerNotificationPayload(
                    job_id=job.job_id,
                    session_id=session_id,
                    conversation_id=job.created_from_session_id,
                    text=text,
                    level=level,
                ),
                source="scheduler",
            )
        )

    async def _record_delivery(
        self,
        *,
        job: CronJob,
        address: ChatAddress,
        session_id: str,
        text: str,
        source: str,
        delivery_mode: str,
        message_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self._message_delivery_store is None:
            return
        try:
            await self._message_delivery_store.record(
                target_chat_address=address.chat_key,
                platform=address.channel,
                target_type=address.target_type,
                target_id=address.target_id,
                source_session_id=session_id,
                source_chat_address=job.created_from_chat_address or address.chat_key,
                source_user_id=job.created_by_user_id,
                source=source,
                delivery_mode=delivery_mode,
                status="sent",
                message_id=message_id,
                text=text,
                metadata=metadata,
            )
        except Exception:
            logger.warning(
                "scheduler.delivery_audit_failed",
                job_id=job.job_id,
                message_id=message_id,
                exc_info=True,
            )

    # ── Validators ────────────────────────────────────────

    def _validate_prompt(self, prompt: str) -> None:
        if not prompt.strip():
            raise ValueError("prompt must not be empty")
        if len(prompt) > self._config.max_prompt_chars:
            raise ValueError(
                f"prompt must be <= {self._config.max_prompt_chars} characters"
            )

    @staticmethod
    def _normalize_executor_settings(
        *,
        executor_type: str,
        script_command: str,
        script_working_dir: str,
        script_timeout_seconds: int,
    ) -> tuple[Literal["agent", "script_then_agent"], str, str, int]:
        if executor_type not in {"agent", "script_then_agent"}:
            raise ValueError("executor_type must be one of: agent, script_then_agent")
        if executor_type == "agent":
            return "agent", "", "", _DEFAULT_SCRIPT_TIMEOUT_SECONDS

        normalized_command = script_command.strip()
        if not normalized_command:
            raise ValueError(
                "script_command is required for executor_type='script_then_agent'"
            )
        if script_timeout_seconds <= 0:
            raise ValueError("script_timeout_seconds must be > 0")
        return (
            "script_then_agent",
            normalized_command,
            script_working_dir.strip(),
            script_timeout_seconds,
        )

    def _validate_interval(self, interval_seconds: int | None) -> None:
        if (
            interval_seconds is None
            or interval_seconds < self._config.min_interval_seconds
        ):
            raise ValueError(
                "interval_seconds must be >= "
                f"{self._config.min_interval_seconds} for mode='interval'"
            )

    def _validate_and_get_next_cron(
        self, cron_expression: str | None, *, now: datetime
    ) -> str:
        """Validate a cron expression and return the next fire time as ISO."""
        if not cron_expression:
            raise ValueError("cron_expression is required for mode='cron'")
        if len(cron_expression.split()) != 5:
            raise ValueError(
                "Invalid cron expression: must use standard 5-field syntax"
            )
        try:
            cron = croniter(cron_expression, now)
        except (ValueError, KeyError) as exc:
            raise ValueError(f"Invalid cron expression: {exc}") from exc
        next_dt = cron.get_next(datetime)
        if next_dt <= now:
            raise ValueError("cron expression must resolve to a future time")
        following_dt = cron.get_next(datetime)
        interval_seconds = (following_dt - next_dt).total_seconds()
        if interval_seconds < self._config.min_interval_seconds:
            raise ValueError(
                "cron_expression interval must be >= "
                f"{self._config.min_interval_seconds} seconds"
            )
        return next_dt.isoformat()

    @staticmethod
    def _validate_max_runs(max_runs: int | None) -> None:
        if max_runs is not None and max_runs <= 0:
            raise ValueError("max_runs must be > 0")

    @staticmethod
    def _normalize_fire_at(fire_at: str, *, now: datetime) -> str:
        dt = datetime.fromisoformat(fire_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        dt = dt.astimezone(UTC)
        if dt <= now:
            raise ValueError("fire_at must be in the future")
        return dt.isoformat()


def _safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
