"""Centralized asyncio task lifecycle manager.

Provides a unified way to create, track, cancel, and observe background
tasks across the application and plugins.  Every managed task is named,
owned (by a plugin id or a core module), and automatically cleaned up
when its owner is disabled or the application shuts down.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable, Coroutine, Literal

import structlog

from nahida_bot.core.context import current_agent_run
from nahida_bot.core.task_runtime import independent_deadline_scope
from nahida_bot.core.task_runtime.effects import Effect, digest, fresh_operation
from nahida_bot.core.task_runtime.permits import Boundary, PermitPool
from nahida_bot.db.repositories.coordination import CoordinationStore

logger = structlog.get_logger(__name__)

# Type aliases
OnErrorCallback = Callable[[str, Exception], Awaitable[None]]


# ── Public data types ──────────────────────────────────────


@dataclass(slots=True, frozen=True)
class TaskInfo:
    """Immutable snapshot of a managed task's metadata."""

    name: str
    owner: str
    status: Literal["running", "cancelled", "done", "failed"]
    created_at: datetime
    kind: Literal["oneshot", "interval", "reconnecting"]
    error: str | None = None


# ── Internal bookkeeping ───────────────────────────────────


@dataclass(slots=True)
class _ManagedTask:
    """Internal tracking record for one task."""

    name: str
    owner: str
    source_coro: Coroutine[Any, Any, Any]
    task: asyncio.Task[Any]
    created_at: datetime
    kind: str  # oneshot | interval | reconnecting
    on_error: OnErrorCallback | None
    # Mutable status — updated via done_callback
    status: Literal["running", "cancelled", "done", "failed"] = "running"
    error: str | None = None
    started: bool = False
    admission_check: Callable[[], None] | None = None


# ── TaskManager ────────────────────────────────────────────


class TaskManager:
    """Centralized asyncio task lifecycle manager.

    Every task has a unique ``{owner}:{name}`` key.  Owners are typically
    plugin ids or ``"core.<module>"`` strings.  When a plugin is disabled,
    :meth:`cancel_by_owner_and_await` cancels all its tasks.

    Usage::

        tm = TaskManager()
        tm.spawn("polling", poll_loop(), owner="plugin.telegram")
        tm.spawn_interval("heartbeat", send_ping, owner="core.gateway",
                          interval_seconds=15)
        # On shutdown:
        await tm.shutdown(timeout=10)
    """

    def __init__(self) -> None:
        self.coordination_store: CoordinationStore | None = None
        self.permits: PermitPool | None = None
        self._tasks: dict[str, _ManagedTask] = {}
        self._by_owner: dict[str, set[str]] = defaultdict(set)
        self._completed: dict[str, TaskInfo] = {}
        self._logger = structlog.get_logger("task_manager")

    # ── Key helpers ───────────────────────────────────

    @staticmethod
    def _key(owner: str, name: str) -> str:
        return f"{owner}:{name}"

    # ── Spawning ──────────────────────────────────────

    def spawn(
        self,
        name: str,
        coro: Coroutine[Any, Any, Any],
        *,
        owner: str,
        kind: Literal["oneshot", "interval", "reconnecting"] = "oneshot",
        on_error: OnErrorCallback | None = None,
        admission_check: Callable[[], None] | None = None,
    ) -> asyncio.Task[Any]:
        """Register and start a named background task.

        Raises:
            ValueError: If a task with the same owner+name already exists.
        """
        key = self._key(owner, name)
        existing = self._tasks.get(key)
        if existing is not None and existing.task.done():
            self._finalize_task(key, existing.task)
            existing = self._tasks.get(key)
        if existing is not None:
            coro.close()
            raise ValueError(f"Task '{name}' already exists for owner '{owner}'")

        managed = _ManagedTask(
            name=name,
            owner=owner,
            source_coro=coro,
            task=None,  # type: ignore[arg-type] — set below
            created_at=datetime.now(UTC),
            kind=kind,
            on_error=on_error,
            admission_check=admission_check,
        )

        wrapped = self._run_tracked(coro, managed)
        try:
            with independent_deadline_scope():
                task = asyncio.create_task(wrapped, name=f"tm:{key}")
        except BaseException:
            # create_task can fail before the wrapper gets a chance to start
            # (for example, when no loop is available).  Close both coroutine
            # objects so rejected plugin work is never left unawaited.
            wrapped.close()
            coro.close()
            raise
        managed.task = task

        self._tasks[key] = managed
        self._by_owner[owner].add(key)
        self._completed.pop(key, None)

        task.add_done_callback(self._make_done_callback(key))

        self._logger.debug(
            "task_manager.spawned",
            task_name=name,
            owner=owner,
            kind=kind,
        )
        return task

    def spawn_interval(
        self,
        name: str,
        func: Callable[[], Awaitable[None]],
        *,
        owner: str,
        interval_seconds: float,
        initial_delay: float = 0.0,
        on_error: OnErrorCallback | None = None,
        admission_check: Callable[[], None] | None = None,
    ) -> asyncio.Task[Any]:
        """Spawn a task that calls *func* every *interval_seconds*."""

        async def _loop() -> None:
            if initial_delay > 0:
                await asyncio.sleep(initial_delay)
            while True:
                if admission_check:
                    admission_check()
                await func()
                await asyncio.sleep(interval_seconds)

        return self.spawn(
            name,
            _loop(),
            owner=owner,
            kind="interval",
            on_error=on_error,
            admission_check=admission_check,
        )

    def spawn_reconnecting(
        self,
        name: str,
        factory: Callable[[], Coroutine[Any, Any, None]],
        *,
        owner: str,
        initial_delay: float = 1.0,
        max_delay: float = 60.0,
        backoff_factor: float = 2.0,
        on_error: OnErrorCallback | None = None,
    ) -> asyncio.Task[Any]:
        """Spawn a reconnecting loop around a coroutine factory.

        The *factory* is called repeatedly.  On success it is called again
        immediately; on failure the call is retried after an exponential
        backoff (starting at *initial_delay*, capped at *max_delay*).
        """

        async def _reconnect_loop() -> None:
            delay = initial_delay
            while True:
                try:
                    await factory()
                    delay = initial_delay  # reset on clean exit
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await self._handle_task_error(
                        name=name,
                        owner=owner,
                        kind="reconnecting",
                        on_error=on_error,
                        exc=exc,
                    )
                await asyncio.sleep(delay)
                delay = min(delay * backoff_factor, max_delay)

        return self.spawn(
            name,
            _reconnect_loop(),
            owner=owner,
            kind="reconnecting",
            on_error=on_error,
        )

    # ── Cancellation ──────────────────────────────────

    def cancel(self, name: str) -> bool:
        """Cancel a named task.  *name* is the full ``owner:name`` key.

        Returns ``True`` if the task was found and cancelled.
        """
        managed = self._tasks.get(name)
        if managed is None:
            return False
        if managed.task.done():
            self._finalize_task(name, managed.task)
            return False
        managed.task.cancel()
        return True

    async def cancel_and_await(self, name: str, timeout: float = 5.0) -> bool:
        """Cancel a task and wait for it to finish."""
        managed = self._tasks.get(name)
        if managed is None:
            return False
        if managed.task.done():
            self._finalize_task(name, managed.task)
            return True
        managed.task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(managed.task), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return True

    def cancel_by_owner(self, owner: str) -> list[str]:
        """Cancel all tasks belonging to *owner*.  Returns cancelled keys."""
        keys = list(self._by_owner.get(owner, set()))
        cancelled: list[str] = []
        for key in keys:
            managed = self._tasks.get(key)
            if managed is not None and not managed.task.done():
                managed.task.cancel()
                cancelled.append(key)
            elif managed is not None:
                self._finalize_task(key, managed.task)
        return cancelled

    async def _cancel_group(
        self, keys: list[str], timeout: float
    ) -> tuple[list[str], bool]:
        """Bound the observer wait even if a task suppresses cancellation."""
        running: dict[str, asyncio.Task[Any]] = {}
        for key in keys:
            managed = self._tasks.get(key)
            if managed is None:
                continue
            if managed.task.done():
                self._finalize_task(key, managed.task)
            else:
                managed.task.cancel()
                running[key] = managed.task
        if not running:
            return [], True
        _, pending = await asyncio.wait(set(running.values()), timeout=timeout)
        if pending:
            self._logger.warning("task_manager.drain_incomplete", pending=len(pending))
        return list(running), not pending

    async def drain_plugin(self, owner: str, timeout: float) -> bool:
        _, drained = await self._cancel_group(
            list(self._by_owner.get(owner, set())), timeout
        )
        return drained

    async def cancel_by_owner_and_await(
        self, owner: str, timeout: float = 5.0
    ) -> list[str]:
        keys, _ = await self._cancel_group(
            list(self._by_owner.get(owner, set())), timeout
        )
        return keys

    async def cancel_all_and_await(self, timeout: float = 10.0) -> list[str]:
        keys, _ = await self._cancel_group(list(self._tasks), timeout)
        return keys

    # ── Query ─────────────────────────────────────────

    def list_tasks(self, *, owner: str | None = None) -> list[TaskInfo]:
        """Return snapshots of managed tasks, optionally filtered by *owner*."""
        results: list[TaskInfo] = []
        for managed in self._tasks.values():
            if owner is not None and managed.owner != owner:
                continue
            results.append(self._to_info(managed))
        for info in self._completed.values():
            if owner is not None and info.owner != owner:
                continue
            results.append(info)
        return results

    def get_task(self, name: str) -> TaskInfo | None:
        """Return a snapshot of one task by its ``owner:name`` key."""
        managed = self._tasks.get(name)
        if managed is not None:
            return self._to_info(managed)
        return self._completed.get(name)

    # ── Lifecycle ─────────────────────────────────────

    async def shutdown(self, timeout: float = 10.0) -> None:
        """Graceful shutdown: cancel all tasks and await them."""
        self._logger.info("task_manager.shutting_down")
        cancelled = await self.cancel_all_and_await(timeout=timeout)
        if cancelled:
            self._logger.info(
                "task_manager.shutdown_complete",
                cancelled_count=len(cancelled),
            )
        else:
            self._logger.info("task_manager.shutdown_complete")

    # ── Internal helpers ──────────────────────────────

    async def _run_tracked(
        self,
        coro: Coroutine[Any, Any, Any],
        managed: _ManagedTask,
    ) -> None:
        """Wrap a coroutine with error handling and status tracking."""
        token = current_agent_run.set(None)
        try:
            if managed.admission_check:
                await self._run_plugin_task(coro, managed)
            else:
                managed.started = True
                await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._handle_task_error(
                name=managed.name,
                owner=managed.owner,
                kind=managed.kind,
                on_error=managed.on_error,
                exc=exc,
            )
            raise

        finally:
            current_agent_run.reset(token)

    async def _run_plugin_task(
        self,
        coro: Coroutine[Any, Any, Any],
        managed: _ManagedTask,
    ) -> None:
        key = self._key(managed.owner, managed.name)

        def check() -> None:
            if self._tasks.get(key) is not managed or managed.task.cancelling():
                raise asyncio.CancelledError
            assert managed.admission_check
            managed.admission_check()

        async with self.plugin_admission(
            managed.owner, managed.name, check, managed.kind
        ):
            managed.started = True
            await coro

    @asynccontextmanager
    async def plugin_admission(
        self, owner: str, name: str, check: Callable[[], None], kind: str = "oneshot"
    ) -> AsyncIterator[None]:
        """Hold one lease until owned work exits, including SDK tasks with a result."""
        if self.coordination_store is None and self.permits is None:
            check()
            yield
            return
        key = self._key(owner, name)
        fingerprint = digest(key, kind, fresh_operation())
        operation = Effect("plugin_task", fresh_operation(), fingerprint)

        def binding() -> Boundary:
            check()
            return Boundary("plugin_task", owner, key, fingerprint, owner, 1)

        approved = binding()
        store = self.coordination_store
        with ExitStack() as stack:
            if store is None:
                if self.permits:
                    stack.enter_context(approved.consume(self.permits, binding()))
            else:
                async with operation.issue(store, "plugin_task") as attempt:
                    if attempt.receipt:
                        raise RuntimeError("Task already admitted")
                    if self.permits:
                        stack.enter_context(approved.consume(self.permits, binding()))
                    attempt.started = True
                    attempt.receipt = "admitted"
            check()
            yield

    async def _handle_task_error(
        self,
        *,
        name: str,
        owner: str,
        kind: str,
        on_error: OnErrorCallback | None,
        exc: Exception,
    ) -> None:
        """Log one task error and invoke the optional error callback."""
        self._logger.exception(
            "task_manager.task_failed",
            task_name=name,
            owner=owner,
            kind=kind,
        )
        if on_error is None:
            return
        try:
            await on_error(name, exc)
        except Exception:
            self._logger.exception(
                "task_manager.error_callback_failed",
                task_name=name,
            )

    def _make_done_callback(self, key: str) -> Callable[[asyncio.Task[Any]], None]:
        """Create a done_callback that updates the managed task's status."""

        def _on_done(task: asyncio.Task[Any]) -> None:
            self._finalize_task(key, task)

        return _on_done

    def _finalize_task(self, key: str, task: asyncio.Task[Any]) -> None:
        """Move a finished task from the active registry to completed snapshots."""
        managed = self._tasks.get(key)
        if managed is None or managed.task is not task:
            return

        if not task.done():
            return
        # One owner for every pre-start exit, including cancellation while
        # waiting for admission and cancellation before the wrapper ran.
        if not managed.started:
            managed.source_coro.close()
        if task.cancelled():
            managed.status = "cancelled"
        else:
            exc = task.exception()
            if exc is not None:
                managed.status = "failed"
                managed.error = str(exc)
            else:
                managed.status = "done"

        self._completed[key] = self._to_info(managed)
        self._tasks.pop(key, None)
        owner_keys = self._by_owner.get(managed.owner)
        if owner_keys is not None:
            owner_keys.discard(key)
            if not owner_keys:
                self._by_owner.pop(managed.owner, None)

        self._logger.debug(
            "task_manager.task_done",
            task_name=managed.name,
            owner=managed.owner,
            status=managed.status,
        )

    @staticmethod
    def _to_info(managed: _ManagedTask) -> TaskInfo:
        return TaskInfo(
            name=managed.name,
            owner=managed.owner,
            status=managed.status,
            created_at=managed.created_at,
            kind=managed.kind,  # type: ignore[arg-type]
            error=managed.error,
        )
