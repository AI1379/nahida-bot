"""High-level local agent orchestration service."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol
from uuid import uuid4

import structlog

from nahida_bot.agent.control import resolve_agent_native
from nahida_bot.agent.loop import AgentRunResult
from nahida_bot.agent.memory.models import ConversationTurn
from nahida_bot.agent.orchestration.executors import AgentRunExecutor
from nahida_bot.agent.orchestration.models import (
    AgentRun,
    AgentRunKind,
    AgentRunPayload,
    AgentRunStatus,
    BackgroundTask,
    SubagentSpec,
    TaskRuntime,
    utc_now,
)
from nahida_bot.agent.orchestration.policy import OrchestrationPolicy
from nahida_bot.agent.orchestration.registry import AgentRegistry
from nahida_bot.agent.orchestration.task_store import BackgroundTaskStore
from nahida_bot.core.context import (
    AgentRunContext,
    SessionContext,
    current_agent_run,
    current_session,
)
from nahida_bot.core.task_runtime import independent_deadline_scope
from nahida_bot.core.task_runtime.native_lane import TurnVerdict
from nahida_bot.core.tool_scope import current_tool_scope
from nahida_bot.core.runtime_settings import (
    RUNTIME_META_KEY,
    merge_runtime_meta,
    runtime_meta_from_session_meta,
)

logger = structlog.get_logger(__name__)


def _delivery_target_from_session(
    session_ctx: SessionContext,
) -> dict[str, str] | None:
    """Build a stable channel delivery target from the parent session.

    Issue #41: the completion notification must be able to reach the channel
    the user actually spoke to. We snapshot ``platform`` (channel) and
    ``chat_id`` (target) at spawn time, because by the time the subagent
    finishes the synthetic child session no longer carries the original
    channel. Returns ``None`` for synthetic/internal sessions (no real
    channel to deliver to).
    """
    platform = (session_ctx.platform or "").strip()
    chat_id = (session_ctx.chat_id or "").strip()
    # ``platform="agent"`` marks a synthetic/internal session (e.g. a nested
    # orchestrator run or a cron fire with no chat). There is no real channel
    # to deliver to in that case — completion stays in the parent session
    # memory only.
    if not platform or platform == "agent" or not chat_id:
        return None
    address = session_ctx.chat_address
    if address is not None and address.is_typed:
        return {
            "channel": address.channel,
            "target": address.target_id,
            "chat_address": address.chat_key,
        }
    return {"channel": platform, "target": chat_id}


class CompletionDeliverer(Protocol):
    """Delivers a subagent completion notification to the originating channel.

    Issue #41: subagent results must reach the user, not just the parent
    session memory. Implementations look up the channel via the delivery
    target captured at spawn time and send a concise notification. Returns
    True only when the notification was actually dispatched, so the
    orchestrator can confirm the matching delivery claim.
    """

    async def deliver(
        self,
        *,
        task: BackgroundTask,
        status: AgentRunStatus,
        summary: str,
        error: str,
    ) -> bool: ...


@dataclass(slots=True, frozen=True)
class OrchestrationConfig:
    """Runtime limits for the local orchestration MVP."""

    max_child_agents_per_run: int = 5
    subagent_timeout_seconds: int = 900
    subagent_concurrency: int = 4
    delivery_claim_ttl_seconds: int = 300
    subagent_notifications_enabled: bool = False
    system_prompt: str = "You are a focused subagent. Complete the delegated task and return a concise result summary."


class AgentOrchestrator:
    """Coordinates local child agent runs and background task state."""

    def __init__(
        self,
        *,
        executor: AgentRunExecutor,
        task_store: BackgroundTaskStore,
        memory_store: Any | None = None,
        policy: OrchestrationPolicy | None = None,
        config: OrchestrationConfig | None = None,
        completion_deliverer: CompletionDeliverer | None = None,
        task_graph: Any | None = None,
        loop_backend: Literal["python", "rust"] = "python",
    ) -> None:
        self._executor = executor
        self._task_store = task_store
        self._memory = memory_store
        self._config = config or OrchestrationConfig()
        self._policy = policy or OrchestrationPolicy(
            max_child_agents_per_run=self._config.max_child_agents_per_run
        )
        self._registry = AgentRegistry()
        self._closing = False
        limit = self._config.subagent_concurrency
        native = resolve_agent_native(loop_backend)
        self._background = native.BackgroundQueue(limit) if native is not None else None
        self._waiters: dict[str, asyncio.Event] = {}
        self._subagent_sem = (
            asyncio.Semaphore(limit) if self._background is None else None
        )
        # Issue #41: optional channel delivery hook. When absent (tests,
        # headless runs), completion only writes to the parent session memory.
        self._deliverer = completion_deliverer
        # M4.2: Rust builds pass nahida_exec_native.TaskGraph(); the default
        # Python runtime keeps ``None`` and its original orchestration path.
        self._task_graph = task_graph
        self._spawn_lock = asyncio.Lock()

    @asynccontextmanager
    async def root_run(
        self, session_id: str, task_id: str, verdict: TurnVerdict
    ) -> AsyncIterator[AgentRunContext | None]:
        """Track the real root. Child executors already registered their own run."""
        graph = self._task_graph
        if graph is None or current_agent_run.get() is not None:
            yield None
            return
        graph.register(task_id, session_id, session_id)
        graph.start(task_id)
        status = "failed"
        try:
            yield AgentRunContext(uuid4().hex, session_id, session_id, task_id=task_id)
            status = verdict.status
        except (asyncio.CancelledError, GeneratorExit):
            status = "cancelled"
            raise
        finally:
            _, cancelled = graph.finish(task_id, status)
            if cancelled:
                await self._cancel_runs(cancelled)

    async def spawn_subagent(
        self, spec: SubagentSpec, *, attached: bool = False
    ) -> BackgroundTask:
        # Creation awaits SQLite between the limit check and registration. Do
        # not let two calls spend the same final slot or race the drain snapshot.
        async with self._spawn_lock:
            return await self._spawn(spec, attached=attached)

    async def _spawn(self, spec: SubagentSpec, *, attached: bool) -> BackgroundTask:
        if self._closing:
            raise RuntimeError("Agent orchestration is shutting down")
        session_ctx = current_session.get()
        if session_ctx is None:
            raise RuntimeError("No active session context for agent_spawn.")

        run_ctx = current_agent_run.get()
        depth = run_ctx.depth if run_ctx is not None else 0
        requester_session_id = (
            run_ctx.requester_session_id
            if run_ctx is not None
            else session_ctx.session_id
        )
        active_count = self._registry.active_child_count(requester_session_id)
        await self._policy.can_spawn(
            requester_session_id,
            spec,
            active_child_count=active_count,
            depth=depth,
        )

        # Resolve the delegation before creating a task. A malformed tool list
        # must not leave a queued row or consume a child slot.
        allowed, denied = self._policy.compute_child_tool_filter(spec)
        scope = current_tool_scope.get().narrow(
            allowlist=allowed if spec.tool_allowlist else None,
            denylist=denied,
        )
        task_id = f"task_{uuid4().hex[:12]}"
        run_id = f"run_{uuid4().hex[:12]}"
        child_session_id = f"{requester_session_id}:subagent:{task_id}"
        title = spec.label or spec.task.strip().splitlines()[0][:80] or task_id
        parent_task_id = run_ctx.task_id if run_ctx else None

        # Provenance and lifecycle are separate: attached work follows the
        # parent task, background work outlives it with its own stop request.
        if attached and self._task_graph is None:
            raise RuntimeError("Attached subagents require the Rust task graph.")
        graph_parent = parent_task_id
        if (
            graph_parent is not None
            and self._task_graph is not None
            and self._task_graph.get(graph_parent) is None
        ):
            # Root runs are not required to be registered in the task graph.
            graph_parent = None
        if self._task_graph is not None:
            self._task_graph.register(
                task_id,
                requester_session_id,
                child_session_id,
                graph_parent,
                attached,
            )

        task = BackgroundTask(
            task_id=task_id,
            runtime=TaskRuntime.SUBAGENT,
            status=AgentRunStatus.QUEUED,
            requester_session_id=requester_session_id,
            child_session_id=child_session_id,
            parent_task_id=parent_task_id,
            title=title,
            # Issue #41: capture a stable delivery target at spawn time so the
            # completion notification can reach the channel the user actually
            # spoke to, rather than being inferred from the synthetic child
            # session at completion time (where the original channel is gone).
            delivery_target=_delivery_target_from_session(session_ctx),
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        try:
            await self._task_store.create(task)
        except BaseException:
            if self._task_graph is not None:
                self._task_graph.finish(task_id, AgentRunStatus.FAILED.value)
            raise

        run = AgentRun(
            run_id=run_id,
            kind=AgentRunKind.SUBAGENT,
            session_id=child_session_id,
            parent_run_id=run_ctx.run_id if run_ctx else None,
            requester_session_id=requester_session_id,
            task_id=task_id,
            depth=1,
        )
        self._registry.register(run)

        logger.info(
            "subagent.tool_profile",
            task_id=task_id,
            system_denylist_sorted=sorted(self._policy.system_tool_denylist),
            effective_allowlist_sorted=(
                sorted(scope.allowlist) if scope.allowlist is not None else None
            ),
            spec_denylist_sorted=sorted(spec.tool_denylist),
            requested_allowlist_sorted=sorted(spec.tool_allowlist),
        )

        payload = AgentRunPayload(
            user_message=self._build_child_user_message(spec),
            system_prompt=self._build_child_system_prompt(spec),
            requester_session_id=requester_session_id,
            workspace_id=session_ctx.workspace_id,
            provider_id=spec.provider_id,
            model=spec.model,
            reasoning_effort=spec.reasoning_effort,
            tool_allowlist=scope.allowlist,
            tool_filter=scope.denylist,
            timeout_seconds=spec.timeout_seconds
            or self._config.subagent_timeout_seconds,
            # Identity delegation (issue #39): inherit the parent sender's
            # auditable account key. This never escalates capability — the
            # child must still clear the AuthorizationGate for privileged
            # tools — but it stops privileged tools from being rejected as
            # "unknown sender" purely because the child session's
            # platform is synthetic.
            sender_account_key=session_ctx.actor_account_key,
            # Preserve the original channel address so completion delivery
            # targets the chat the user actually spoke to (issue #41).
            chat_address=session_ctx.chat_address,
        )
        from nahida_bot.core.task_runtime.permits import independent_tool_call

        with independent_deadline_scope(), independent_tool_call():
            run.asyncio_task = asyncio.create_task(
                self._run_subagent(run, payload, spec)
            )
        # A task cancelled before its first poll never enters its finally block.
        run.asyncio_task.add_done_callback(lambda _: self._registry.unregister(run_id))
        logger.info(
            "subagent.spawned",
            task_id=task_id,
            run_id=run_id,
            requester_session_id=requester_session_id,
            child_session_id=child_session_id,
        )
        return task

    async def shutdown(self, *, timeout: float = 30.0) -> None:
        """Quiesce background producers before shared memory maintenance is closed."""
        self._closing = True
        async with self._spawn_lock:
            runs = self._registry.all_runs
        tasks = [run.asyncio_task for run in runs if run.asyncio_task is not None]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for run in runs:
            # Cancellation while waiting for the semaphore never entered the body.
            if run.status in {AgentRunStatus.QUEUED, AgentRunStatus.RUNNING}:
                if run.task_id and self._task_graph is not None:
                    self._task_graph.finish(run.task_id, "cancelled")
                self._apply_terminal(
                    run,
                    status=AgentRunStatus.CANCELLED,
                    summary="",
                    error="Service shutdown",
                    terminal_state="cancelled",
                    terminal_reason="service_shutdown",
                )
                await self._task_store.update_status(
                    run.task_id or "",
                    AgentRunStatus.CANCELLED,
                    error="Service shutdown",
                    terminal=True,
                    terminal_state="cancelled",
                    terminal_reason="service_shutdown",
                )
            self._registry.unregister(run.run_id)

    async def wait_for_task(
        self, task_id: str, *, timeout_seconds: float | None = None
    ) -> BackgroundTask | None:
        # TODO(subagent-observability): Expose a non-blocking read/subscribe API
        # for live subagent output instead of only polling the final task ledger.
        # Keep a reference across the scope check. A finishing child may
        # already have left the registry by the time SQLite returns.
        run = self._registry.get_by_task(task_id)
        observer, requester = self._wait_identity()
        graph = self._task_graph
        wait_edge: tuple[str, str] | None = None
        if requester is not None:
            stored = await self._task_store.get(task_id)
            if stored is not None and stored.requester_session_id != requester:
                raise PermissionError("Task is outside the requester scope.")
            if graph is not None and graph.get(task_id) is not None:
                # Permission, same-session deadlock and wait-cycle checks happen
                # before any await; this edge is only an observation.
                graph.wait(observer, task_id, requester)
                if observer is not None:
                    wait_edge = (observer, task_id)
        try:
            if run is not None and run.asyncio_task is not None:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(run.asyncio_task),
                        timeout=timeout_seconds,
                    )
                except TimeoutError:
                    # Timeout ends this observation only; the task keeps running.
                    return await self._task_store.get(task_id)
                except asyncio.CancelledError:
                    # Shield propagates cancellation of the target too. Do not
                    # cancel the observer when it only saw a child stop.
                    current = asyncio.current_task()
                    if current and current.cancelling():
                        raise
                    # The legacy executor also uses CancelledError to notify
                    # a caller of an unrequested runtime interruption.
                    if not run.asyncio_task.cancelled() or (
                        graph is None and not run.stop_requested
                    ):
                        raise
                except Exception:
                    # The runner task records failure state in _run_subagent.
                    pass
            return await self._task_store.get(task_id)
        finally:
            if wait_edge is not None and graph is not None:
                graph.release_wait(*wait_edge)

    async def list_tasks(
        self, requester_session_id: str, *, limit: int = 20
    ) -> list[BackgroundTask]:
        return await self._task_store.list_for_session(
            requester_session_id, limit=limit
        )

    async def stop_task(
        self, requester_session_id: str, task_id: str
    ) -> BackgroundTask | None:
        task = await self._task_store.get(task_id)
        if task is None or task.requester_session_id != requester_session_id:
            return None
        if task.status not in {AgentRunStatus.QUEUED, AgentRunStatus.RUNNING}:
            # A terminal outcome is final: a late stop never rewrites it.
            return task
        cancelled = [task_id]
        if self._task_graph is not None:
            if self._task_graph.get(task_id) is None:
                return task
            _, cancelled = self._task_graph.stop(task_id, requester_session_id)
        if not cancelled:
            # The graph already settled the task; report that state, not a cancel.
            return await self._task_store.get(task_id)
        await self._cancel_runs(cancelled)
        return await self._task_store.get(task_id)

    @staticmethod
    def _wait_identity() -> tuple[str | None, str | None]:
        """Resolve (observer task id, requester session) from the run context."""
        run_ctx = current_agent_run.get()
        if run_ctx is not None:
            return run_ctx.task_id, run_ctx.requester_session_id
        session_ctx = current_session.get()
        if session_ctx is not None:
            return None, session_ctx.session_id
        return None, None

    async def _cancel_runs(self, task_ids: list[str]) -> None:
        """Cancel graph-selected runs and persist their cancelled terminal state."""
        error = "Cancelled by requester."
        queued: list[asyncio.Task[Any]] = []
        for task_id in task_ids:
            run = self._registry.get_by_task(task_id)
            if run is not None:
                run.stop_requested = True
                was_queued = run.status == AgentRunStatus.QUEUED
                if run.asyncio_task is not None and not run.asyncio_task.done():
                    run.asyncio_task.cancel()
                    if was_queued:
                        # A queued run never entered the executor: wait until it
                        # releases registry/semaphore state before returning.
                        queued.append(run.asyncio_task)
                self._registry.set_status(
                    run.run_id, AgentRunStatus.CANCELLED, error=error
                )
        # Signal all descendants before yielding to a potentially slow write.
        for task_id in task_ids:
            await self._task_store.update_status(
                task_id,
                AgentRunStatus.CANCELLED,
                error=error,
                terminal=True,
                terminal_state="cancelled",
                terminal_reason="cancelled",
            )
        if queued:
            await asyncio.gather(*queued, return_exceptions=True)

    async def _claim_terminal(
        self,
        run: AgentRun,
        status: AgentRunStatus,
        *,
        terminal_state: str,
        terminal_reason: str,
        summary: str,
        error: str,
    ) -> tuple[AgentRunStatus, str, str, str, str]:
        """Settle in the graph first; the first terminal state wins.

        A finishing parent closes attached children (never background ones):
        those children are cancelled and persisted before this run settles.
        """
        if self._task_graph is None:
            return status, terminal_state, terminal_reason, summary, error
        actual, cancelled = self._task_graph.finish(run.task_id or "", status.value)
        if cancelled:
            await self._cancel_runs(cancelled)
        if actual == status.value:
            return status, terminal_state, terminal_reason, summary, error
        if actual == AgentRunStatus.CANCELLED.value:
            return (
                AgentRunStatus.CANCELLED,
                "cancelled",
                "cancelled",
                "",
                run.error or "Cancelled.",
            )
        return AgentRunStatus(actual), "failed", actual, "", error

    @asynccontextmanager
    async def _child_slot(self, run_id: str) -> AsyncIterator[None]:
        """One admission owner. A cancelled waiter can already have a grant."""
        if self._subagent_sem is not None:
            async with self._subagent_sem:
                yield
            return
        queue = self._background
        assert queue is not None
        granted = queue.submit(run_id)
        try:
            if not granted:
                wake = self._waiters[run_id] = asyncio.Event()
                await wake.wait()
            yield
        finally:
            self._waiters.pop(run_id, None)
            if (next_run := queue.release(run_id)) is not None:
                self._waiters.pop(next_run).set()

    async def _run_subagent(
        self, run: AgentRun, payload: AgentRunPayload, spec: SubagentSpec
    ) -> object:
        try:
            async with self._child_slot(run.run_id):
                # Cancelled while queued: the graph already holds the terminal
                # state and the caller persisted it; never start the executor.
                if self._task_graph is not None and not self._task_graph.start(
                    run.task_id or ""
                ):
                    return None
                run.status = AgentRunStatus.RUNNING
                run.started_at = utc_now()
                try:
                    # A failed start write must settle the graph and queued row
                    # before the only driver leaves the registry.
                    await self._task_store.update_status(
                        run.task_id or "", AgentRunStatus.RUNNING
                    )
                    await self._prepare_child_session(run, payload, spec)
                    # TODO(subagent-observability): Route executor stream events into
                    # the task event stream so WebUI/API callers can inspect live
                    # subagent reasoning/output/tool progress while the task is running.
                    result = await self._executor.run(run, payload)
                    status, summary, error = self._map_run_result_to_task(result)
                    await self._settle(
                        run,
                        status,
                        terminal_state=result.terminal_state,
                        terminal_reason=result.terminal_reason,
                        summary=summary,
                        error=error,
                        notify=spec.notify_policy != "silent",
                    )
                    return result
                except asyncio.CancelledError:
                    await self._settle(
                        run,
                        AgentRunStatus.CANCELLED,
                        terminal_state="cancelled",
                        terminal_reason="cancelled",
                        summary="",
                        error="Cancelled.",
                        notify=spec.notify_policy != "silent",
                    )
                    raise
                except TimeoutError:
                    await self._settle(
                        run,
                        AgentRunStatus.TIMED_OUT,
                        terminal_state="failed",
                        terminal_reason="timeout",
                        summary="",
                        error="Subagent timed out.",
                        notify=spec.notify_policy != "silent",
                    )
                    return None
                except Exception as exc:
                    await self._settle(
                        run,
                        AgentRunStatus.FAILED,
                        terminal_state="failed",
                        terminal_reason=type(exc).__name__,
                        summary="",
                        error=f"{type(exc).__name__}: {exc}",
                        notify=spec.notify_policy != "silent",
                    )
                    logger.exception("subagent.failed", task_id=run.task_id)
                    return None
        finally:
            # Also runs for a task cancelled while queued on the semaphore: no
            # ghost registry entry and no leaked child slot.
            self._registry.unregister(run.run_id)

    async def _settle(
        self,
        run: AgentRun,
        status: AgentRunStatus,
        *,
        terminal_state: str,
        terminal_reason: str,
        summary: str,
        error: str,
        notify: bool,
    ) -> None:
        """Persist the winning terminal state (graph first, then ledger + delivery)."""
        (
            status,
            terminal_state,
            terminal_reason,
            summary,
            error,
        ) = await self._claim_terminal(
            run,
            status,
            terminal_state=terminal_state,
            terminal_reason=terminal_reason,
            summary=summary,
            error=error,
        )
        self._apply_terminal(
            run,
            status=status,
            summary=summary,
            error=error,
            terminal_state=terminal_state,
            terminal_reason=terminal_reason,
        )
        await self._task_store.update_status(
            run.task_id or "",
            status,
            summary=summary,
            error=error,
            terminal=True,
            terminal_state=terminal_state,
            terminal_reason=terminal_reason,
        )
        if notify:
            await self._deliver_completion(run, status, summary, error)

    def _map_run_result_to_task(
        self,
        result: AgentRunResult,
    ) -> tuple[AgentRunStatus, str, str]:
        """Map the loop's trusted terminal state to a task-ledger status.

        Per issue #42 the ledger must inherit the loop's terminal verdict
        rather than inferring success from non-empty text. Only
        ``completed`` maps to ``SUCCEEDED``. ``incomplete`` (max steps,
        partial tool failures, etc.) maps to ``FAILED`` with an explicit
        reason so the canonical ledger never claims success for a run that
        the loop did not actually complete. An empty/unknown terminal state
        is treated as ``unverified`` and likewise never reported as success.
        """
        summary = result.final_response.strip()
        terminal = (result.terminal_state or "").strip()
        if self._background is not None:
            status = AgentRunStatus(self._background.status(terminal, bool(summary)))
        elif terminal == "completed" and summary:
            status = AgentRunStatus.SUCCEEDED
        elif terminal == "cancelled":
            status = AgentRunStatus.CANCELLED
        else:
            status = AgentRunStatus.FAILED
        if status is AgentRunStatus.SUCCEEDED:
            return status, summary, ""
        if status is AgentRunStatus.CANCELLED:
            return (
                status,
                summary,
                result.error or "Subagent run was cancelled.",
            )
        if terminal == "completed":
            return status, "", "Subagent completed without a final response."
        if terminal == "incomplete":
            reason = result.terminal_reason or "incomplete"
            return (
                AgentRunStatus.FAILED,
                summary,
                f"Subagent did not complete ({reason}).",
            )
        if terminal == "failed":
            return (
                AgentRunStatus.FAILED,
                summary,
                f"Subagent run failed: {result.error or result.terminal_reason or 'unknown'}",
            )
        # Unverified: the executor returned without a trusted terminal state
        # (e.g. legacy executor, unexpected early return). Fail-closed.
        return (
            AgentRunStatus.FAILED,
            summary,
            "Subagent finished with unverified terminal state.",
        )

    @staticmethod
    def _apply_terminal(
        run: AgentRun,
        *,
        status: AgentRunStatus,
        summary: str,
        error: str,
        terminal_state: str,
        terminal_reason: str,
    ) -> None:
        run.status = status
        if summary:
            run.summary = summary
        if error:
            run.error = error
        run.ended_at = utc_now()

    def _build_child_system_prompt(self, spec: SubagentSpec) -> str:
        parts = [self._config.system_prompt]
        if spec.instructions:
            parts.append("Task-specific instructions:\n" + spec.instructions)
        parts.append("Do not spawn subagents. Return only the useful result summary.")
        return "\n\n".join(parts)

    async def _prepare_child_session(
        self,
        run: AgentRun,
        payload: AgentRunPayload,
        spec: SubagentSpec,
    ) -> None:
        if self._memory is None:
            return
        await self._memory.ensure_session(
            run.session_id, workspace_id=payload.workspace_id
        )
        meta: dict[str, Any] = {
            "requester_session_id": payload.requester_session_id,
            "parent_run_id": run.parent_run_id or "",
            "task_id": run.task_id or "",
            "run_kind": run.kind.value,
        }
        if payload.provider_id:
            meta["provider_id"] = payload.provider_id
        if payload.model:
            meta["model"] = payload.model
        if payload.reasoning_effort:
            existing = await self._memory.get_session_meta(run.session_id)
            runtime = runtime_meta_from_session_meta(existing)
            meta[RUNTIME_META_KEY] = merge_runtime_meta(
                runtime,
                {"reasoning": {"effort": payload.reasoning_effort}},
            )
        await self._memory.update_session_meta(run.session_id, meta)
        await self._seed_child_context(run, payload, spec)

    async def _seed_child_context(
        self,
        run: AgentRun,
        payload: AgentRunPayload,
        spec: SubagentSpec,
    ) -> None:
        if self._memory is None or spec.context_mode == "isolated":
            return
        records = await self._memory.get_recent(payload.requester_session_id, limit=20)
        records = [
            record
            for record in records
            if record.turn.role in {"user", "assistant"} and record.turn.content.strip()
        ]
        if not records:
            return

        if spec.context_mode == "fork":
            for record in records:
                metadata = dict(record.turn.metadata or {})
                metadata["forked_from_session"] = payload.requester_session_id
                metadata["forked_turn_id"] = record.turn_id
                await self._memory.append_turn(
                    run.session_id,
                    ConversationTurn(
                        role=record.turn.role,
                        content=record.turn.content,
                        source=f"subagent_fork:{record.turn.source}",
                        metadata=metadata,
                    ),
                )
            return

        if spec.context_mode == "summary" and not spec.handoff_summary:
            excerpt = self._format_parent_context_excerpt(records)
            if excerpt:
                await self._memory.append_turn(
                    run.session_id,
                    ConversationTurn(
                        role="user",
                        content=(
                            "Parent context excerpt for the delegated task:\n" + excerpt
                        ),
                        source="subagent_context_summary",
                        metadata={"source_session_id": payload.requester_session_id},
                    ),
                )

    @staticmethod
    def _format_parent_context_excerpt(
        records: list[Any], *, max_chars: int = 6000
    ) -> str:
        lines: list[str] = []
        remaining = max_chars
        for record in records:
            label = "User" if record.turn.role == "user" else "Assistant"
            text = " ".join(record.turn.content.split())
            if not text:
                continue
            line = f"{label}: {text}"
            if len(line) > remaining:
                line = line[: max(0, remaining - 3)].rstrip() + "..."
            lines.append(line)
            remaining -= len(line) + 1
            if remaining <= 0:
                break
        return "\n".join(lines)

    @staticmethod
    def _build_child_user_message(spec: SubagentSpec) -> str:
        parts = ["Delegated task:\n" + spec.task]
        if spec.handoff_summary:
            parts.append("Parent context summary:\n" + spec.handoff_summary)
        parts.append("Complete the task independently and report the result.")
        return "\n\n".join(parts)

    async def _deliver_completion(
        self,
        run: AgentRun,
        status: AgentRunStatus,
        summary: str,
        error: str,
    ) -> None:
        if run.requester_session_id and self._memory is not None:
            content = (
                f"Subagent task {run.task_id} completed with status {status.value}."
            )
            if summary:
                content += f"\nSummary:\n{summary}"
            if error:
                content += f"\nError:\n{error}"
            await self._memory.append_turn(
                run.requester_session_id,
                ConversationTurn(
                    role="system",
                    content=content,
                    source="subagent_completed",
                    metadata={
                        "event_type": "subagent_completed",
                        "task_id": run.task_id,
                        "child_session_id": run.session_id,
                        "status": status.value,
                        "summary": summary,
                        "error": error,
                    },
                ),
            )

        # Issue #41: channel delivery so the user actually sees the result.
        # ``notify_policy=silent`` keeps completion queryable via agent_list /
        # the API but sends nothing to the channel. ``done_only`` (default)
        # dispatches a concise notification through the completion deliverer
        # when a stable target was captured at spawn. A database claim is
        # acquired before the external side effect so concurrent callbacks do
        # not both send. Failed attempts release their exact claim; abandoned
        # claims become reclaimable after the configured lease timeout.
        # The operator's global switch controls channel sends only; the parent
        # completion event above and the task ledger remain available.
        if (
            not self._config.subagent_notifications_enabled
            or self._deliverer is None
            or run.task_id is None
        ):
            return
        task = await self._task_store.get(run.task_id)
        if task is None or task.delivered_at is not None:
            return
        if not task.delivery_target:
            return
        claimed_at = utc_now()
        stale_before = claimed_at - timedelta(
            seconds=max(1, self._config.delivery_claim_ttl_seconds)
        )
        try:
            claimed = await self._task_store.claim_delivery(
                run.task_id,
                claimed_at=claimed_at,
                stale_before=stale_before,
            )
        except Exception:
            logger.exception("subagent.delivery_claim_failed", task_id=run.task_id)
            return
        if not claimed:
            return

        try:
            delivered = await self._deliverer.deliver(
                task=task,
                status=status,
                summary=summary,
                error=error,
            )
        except Exception:
            logger.exception("subagent.delivery_failed", task_id=run.task_id)
            await self._release_delivery_claim(run.task_id, claimed_at)
            return
        if not delivered:
            await self._release_delivery_claim(run.task_id, claimed_at)
            return

        delivered_at = utc_now()
        try:
            marked = await self._task_store.mark_delivered(
                run.task_id,
                claimed_at=claimed_at,
                delivered_at=delivered_at,
            )
        except Exception:
            logger.exception("subagent.delivery_mark_failed", task_id=run.task_id)
            return
        if marked:
            logger.info(
                "subagent.delivered",
                task_id=run.task_id,
                status=status.value,
                target=task.delivery_target,
            )
        else:
            logger.warning(
                "subagent.delivery_claim_lost",
                task_id=run.task_id,
                target=task.delivery_target,
            )

    async def _release_delivery_claim(self, task_id: str, claimed_at: datetime) -> None:
        try:
            await self._task_store.release_delivery_claim(
                task_id, claimed_at=claimed_at
            )
        except Exception:
            logger.exception("subagent.delivery_release_failed", task_id=task_id)
