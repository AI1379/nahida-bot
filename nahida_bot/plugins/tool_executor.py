"""Tool execution adapter backed by the plugin tool registry."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Iterator

from nahida_bot.agent.loop import ToolExecutionResult, ToolExecutor
from nahida_bot.agent.providers import ToolCall, ToolDefinition
from nahida_bot.core.task_runtime.permits import PermitBatch, PermitPool
from nahida_bot.core.task_runtime.dispatch import dispatch_guarded
from nahida_bot.core.task_runtime.effects import EffectUnconfirmed
from nahida_bot.db.repositories.coordination import (
    CoordinationConflict,
    CoordinationStore,
)
from nahida_bot.plugins.registry import ToolEntry, ToolRegistry
from nahida_bot.plugins.tooling import ToolFailure
from nahida_bot.plugins.plugin_calls import PluginCallbackError
from nahida_bot.core.exec_runner import ExecCommandError, ExecRunner


def tool_entry_to_definition(entry: ToolEntry) -> ToolDefinition:
    """Convert a registered plugin tool into a provider-facing definition."""
    return ToolDefinition(
        name=entry.name,
        description=entry.description,
        parameters=entry.parameters,
    )


class RegistryToolExecutor(ToolExecutor):
    """Execute provider tool calls through the plugin ToolRegistry."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        exec_runner: ExecRunner | None = None,
        timeout_overrides: dict[str, float] | None = None,
        permit_pool: PermitPool | None = None,
        wait_permit_pool: PermitPool | None = None,
        coordination_store: CoordinationStore | None = None,
    ) -> None:
        self._registry = registry
        self._exec_runner = exec_runner
        self._timeout_overrides = dict(timeout_overrides or {})
        self._permit_pool = permit_pool
        self._wait_pool = wait_permit_pool
        self._store = coordination_store
        self._permits: ContextVar[PermitBatch | None] = ContextVar(
            "tool_batch_permits", default=None
        )
        self._batch_entries: ContextVar[dict[str, ToolEntry] | None] = ContextVar(
            "tool_batch_entries",
            default=None,
        )

    @contextmanager
    def batch_scope(self) -> Iterator[None]:
        entries = {entry.name: entry for entry in self._registry.all()}
        batch = PermitBatch.capture(self._registry, entries, self._permit_pool)
        token = self._batch_entries.set(entries)
        permits = self._permits.set(batch)
        try:
            yield
        finally:
            if batch is not None:
                batch.closed = True
            self._permits.reset(permits)
            self._batch_entries.reset(token)

    def _entry(self, name: str) -> ToolEntry | None:
        entries = self._batch_entries.get()
        return self._registry.get(name) if entries is None else entries.get(name)

    def timeout_seconds(self, tool_call: ToolCall, default: float) -> float:
        if tool_call.name in self._timeout_overrides:
            return self._timeout_overrides[tool_call.name]
        entry = self._entry(tool_call.name)
        if entry is not None and entry.plugin_id == "builtin-commands":
            if tool_call.name == "exec" and self._exec_runner is not None:
                requested = tool_call.arguments.get("timeout")
                if requested is None or isinstance(requested, (int, float)):
                    return self._exec_runner.tool_budget_seconds(requested)
            if tool_call.name == "agent_wait":
                requested = tool_call.arguments.get("timeout_seconds", 30)
                if isinstance(requested, (int, float)):
                    return max(default, requested + 5)
        return default

    def parallel_safe(self, tool_call: ToolCall) -> bool:
        entry = self._entry(tool_call.name)
        return bool(entry and entry.parallel_safe)

    async def execute(self, tool_call: ToolCall) -> ToolExecutionResult:
        """Run a registered plugin tool with the model-provided arguments."""
        entry = self._entry(tool_call.name)
        if entry is None:
            return ToolExecutionResult.error(
                code="tool_not_registered",
                message=f"Tool '{tool_call.name}' is not registered",
                retryable=False,
            )

        pool = self._permit_pool
        if (
            pool is not None
            and entry.plugin_id == "builtin-commands"
            and entry.name == "agent_wait"
        ):
            # Waiting on a child must never consume its last execution slot.
            # Keep the same generation, authority and effect checks.
            if self._wait_pool is None:
                from nahida_bot.core.task_runtime.native_lane import require_native

                self._wait_pool = require_native().PermitPool(1)
            pool = self._wait_pool
        batch = self._permits.get() or (
            PermitBatch(self._registry, {entry.name: entry}) if pool else None
        )
        try:
            effect = batch.effect(tool_call, entry) if batch and self._store else None
        except (PermissionError, ValueError, TypeError, OverflowError, RecursionError):
            return self._denied()
        try:
            async with (
                effect.issue(self._store, "tool_call")
                if self._store and effect
                else nullcontext()
            ) as attempt:
                if attempt and attempt.receipt:
                    raise EffectUnconfirmed("Already dispatched")

                entered = False

                @contextmanager
                def admit() -> Iterator[None]:
                    nonlocal entered
                    invocation = nullcontext()
                    if pool is not None and batch is not None:
                        # Storage can yield. Bind and consume *after* it, without
                        # another await before entering the registered handler.
                        try:
                            permit = batch.acquire(
                                pool, self._registry, entry, tool_call
                            )
                            invocation = batch.invoking(pool, permit)
                        except (
                            ValueError,
                            TypeError,
                            OverflowError,
                            RecursionError,
                        ) as exc:
                            raise _InvocationDenied from exc
                    with invocation:
                        entered = True
                        if attempt:
                            attempt.started = True
                        yield

                try:
                    result = await dispatch_guarded(
                        entry.handler, admit, **tool_call.arguments
                    )
                except ExecCommandError as exc:
                    if not exc.proven_unstarted:
                        raise
                    # The handler returned a definitive refusal. Record that
                    # failure without claiming the command succeeded or replaying it.
                    result = ToolFailure(exc.code, str(exc))
                except (BlockingIOError, PermissionError) as exc:
                    # Both the plugin catalog and the permit pool can refuse
                    # entry. A handler failure is not evidence of a non-start.
                    if entered:
                        raise
                    if isinstance(exc, BlockingIOError):
                        raise _InvocationBusy from exc
                    raise _InvocationDenied from exc
                if attempt:
                    if (
                        isinstance(result, ToolFailure)
                        and result.code == "effect_unconfirmed"
                    ):
                        raise EffectUnconfirmed("Tool receipt lost")
                    # Only attest to the return from this handler. Network
                    # delivery and exec cleanup have separate evidence.
                    attempt.receipt = (
                        "handler_failed"
                        if isinstance(result, ToolFailure)
                        else "handler_returned"
                    )
        except _InvocationBusy:
            return ToolExecutionResult.error(
                code="invocation_capacity",
                message="No invocation slot available; handler not started.",
                retryable=False,
            )
        except _InvocationDenied:
            return self._denied()
        except (CoordinationConflict, EffectUnconfirmed):
            return ToolExecutionResult.error(
                code="operation_not_replayable",
                message="Operation already issued or awaiting reconciliation.",
                retryable=False,
            )
        except PluginCallbackError as exc:
            return ToolExecutionResult.error(
                code=exc.code, message=str(exc), retryable=False
            )
        except ExecCommandError as exc:
            return ToolExecutionResult.error(
                code=exc.code,
                message=str(exc),
                retryable=False,
                logs=[f"plugin={entry.plugin_id}"],
            )
        if isinstance(result, ToolFailure):
            return ToolExecutionResult.error(
                code=result.code,
                message=str(result),
                retryable=False,
                logs=[f"plugin={entry.plugin_id}"],
            )
        return ToolExecutionResult.success(
            output=result,
            logs=[f"plugin={entry.plugin_id}"],
        )

    @staticmethod
    def _denied() -> ToolExecutionResult:
        return ToolExecutionResult.error(
            code="not_authorized",
            message="Tool invocation is outside the current authorization.",
            retryable=False,
        )

    def definitions(self) -> list[ToolDefinition]:
        """Return all currently registered tools as provider definitions."""
        return [tool_entry_to_definition(entry) for entry in self._registry.all()]

    def tool_requires_admin(self, tool_name: str) -> bool:
        """Expose registry authorization metadata to the agent loop."""
        entry = self._entry(tool_name)
        return bool(entry and entry.requires_admin)

    def tool_scope(self, tool_name: str) -> str:
        """Expose the registry scope mode to the agent loop."""
        entry = self._entry(tool_name)
        return entry.scope if entry else ""


class _InvocationDenied(Exception):
    """No handler was entered. Only this exact pending attempt may be released."""


class _InvocationBusy(Exception):
    """The Rust invocation bound was reached, not a permission refusal."""
