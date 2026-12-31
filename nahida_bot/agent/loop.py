"""Agent loop orchestration for provider and tool execution."""

from __future__ import annotations

import asyncio
import json
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Sequence
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from nahida_bot.agent.control import (
    Control,
    DUPLICATE_CALL_ID,
    NativeCompaction,
    PythonRun,
    resolve_agent_native,
)
from nahida_bot.agent.group_reply import UPDATE_WORK, work_selector
from nahida_bot.core.performance.events import trace_scope
from nahida_bot.core.task_runtime import deadline_scope
from nahida_bot.core.task_runtime.attention import Choice
from nahida_bot.core.task_runtime.permits import dispatch_context, tool_slot
from nahida_bot.core.task_runtime.slices import (
    Phase,
    SliceDriver,
    WorkItem,
    group_tool_active,
)
from nahida_bot.core.task_runtime.stop import StopSignal, combine_stops
from nahida_bot.core.tool_scope import restrict_delegation
from nahida_bot.agent.tool_batch import execute_indexed_batch
from nahida_bot.agent.tool_output import (
    READ_OUTPUT,
    ToolOutputWindow,
    current_output_window,
)
from nahida_bot.agent.turn_budget import CompactionGuard, InputMeasurement

import structlog

from nahida_bot.agent.context import (
    ContextBuilder,
    ContextMessage,
    ContextPart,
    tool_transcript_groups,
)
from nahida_bot.agent.metrics import MetricsCollector, Trace
from nahida_bot.agent.runtime import (
    AgentRunContext,
    AgentRunStore,
    NullAgentRunStore,
    RunRecorder,
)
from nahida_bot.core.config import AgentConfig
from nahida_bot.agent.providers import (
    ChatProvider,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderRequestContext,
    ProviderResponse,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    current_provider_request_context,
    is_failover_eligible_error,
    is_provider_wide_error,
)

if TYPE_CHECKING:
    # AuthorizationGate is referenced only in annotations + duck-typed at
    # runtime (self.authorization.authorize). Imported under TYPE_CHECKING to
    # avoid a top-level loop → identity → plugins → loop circular import.
    from nahida_bot.agent.providers.router import ModelRouter, RoutedModel
    from nahida_bot.identity.authorization import AuthorizationGate

logger = structlog.get_logger(__name__)


class _StopRequested(Exception):
    """Internal sentinel: stop was requested mid provider-call.

    Raised by ``_call_provider_with_retry`` when ``stop_event`` fires during an
    in-flight ``provider.chat()`` (the call is cancelled so httpx aborts the
    request). Caught in ``run_stream`` to emit the cancelled ``done`` event with
    the partial turn. Deliberately NOT a ``ProviderError`` subclass so it
    bypasses the retry path.
    """


class ToolExecutor(ABC):
    """Executor contract for tool calls emitted by providers."""

    @abstractmethod
    async def execute(self, tool_call: ToolCall) -> "ToolExecutionResult":
        """Execute a tool call and return structured result."""
        raise NotImplementedError

    def tool_requires_admin(self, tool_name: str) -> bool:
        """Return whether a registered tool requires an administrator sender."""
        return False

    def tool_scope(self, tool_name: str) -> str:
        """Return the registered tool's scope mode ("" for none)."""
        return ""

    def timeout_seconds(self, tool_call: ToolCall, default: float) -> float:
        """Resolve a trusted tool budget independently of model arguments."""
        return default

    def parallel_safe(self, tool_call: ToolCall) -> bool:
        """Only trusted registered metadata may opt a handler into parallelism."""
        return False

    def batch_scope(self) -> AbstractContextManager[None]:
        """Freeze dispatch metadata for executors that support hot registration."""
        return nullcontext()


@dataclass(slots=True, frozen=True)
class ToolExecutionResult:
    """Structured tool execution result injected back to model context."""

    output: object | None = None
    logs: list[str] = field(default_factory=list)
    is_error: bool = False
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False

    @classmethod
    def success(
        cls,
        output: object | None,
        *,
        logs: list[str] | None = None,
    ) -> "ToolExecutionResult":
        """Create a successful structured tool result."""
        return cls(output=output, logs=list(logs or []), is_error=False)

    @classmethod
    def error(
        cls,
        *,
        code: str,
        message: str,
        retryable: bool,
        logs: list[str] | None = None,
    ) -> "ToolExecutionResult":
        """Create an explainable tool error result."""
        return cls(
            output=None,
            logs=list(logs or []),
            is_error=True,
            error_code=code,
            error_message=message,
            retryable=retryable,
        )


# The runtime loop config IS the pydantic ``AgentConfig`` from core.config.
# Kept under this name for the public ``nahida_bot.agent`` re-export and
# existing call sites; new fields only need to be added to ``AgentConfig``.
# (Resolves the long-standing duplication noted in subtraction-backlog 2.4.)
AgentLoopConfig = AgentConfig


@dataclass(slots=True, frozen=True)
class AgentRunResult:
    """Result from an agent loop execution."""

    final_response: str
    assistant_messages: list[ContextMessage] = field(default_factory=list)
    tool_messages: list[ContextMessage] = field(default_factory=list)
    ordered_transcript: list[ContextMessage] = field(default_factory=list)
    steps: int = 0
    trace_id: str | None = None
    error: str | None = None
    total_usage: TokenUsage | None = None
    # Trusted terminal state propagated from the loop's ``done`` event
    # (issue #42). One of ``completed`` / ``incomplete`` / ``failed`` /
    # ``cancelled``. Empty only for the legacy empty-fallback path that never
    # emitted a real ``done`` event; callers must treat an empty value as
    # ``unverified`` rather than success.
    terminal_state: str = ""
    terminal_reason: str = ""

    @property
    def is_terminal_success(self) -> bool:
        """True only when the loop reports a clean ``completed`` terminal state."""
        return self.terminal_state == "completed"

    @classmethod
    def from_done_event(cls, event: LoopEvent) -> AgentRunResult:
        """Reconstruct a result from a ``done`` :class:`LoopEvent`.

        Centralized so the ``LoopEvent`` → ``AgentRunResult`` mapping is in one
        place — adding a field to either type can't silently drop it the way
        the field-by-field copies did (the Phase 5 ``ordered_transcript``
        omission that left replay dormant in production).
        """
        return cls(
            final_response=event.final_response or "",
            assistant_messages=list(event.assistant_messages or []),
            tool_messages=list(event.tool_messages or []),
            ordered_transcript=list(event.ordered_transcript or []),
            steps=event.steps,
            trace_id=event.trace_id,
            error=event.error,
            total_usage=event.total_usage,
            terminal_state=event.terminal_state or "",
            terminal_reason=event.terminal_reason or "",
        )


@dataclass(slots=True, frozen=True)
class LoopEvent:
    """Streaming event emitted during agent loop execution."""

    type: Literal["text", "tool_start", "tool_end", "done"]
    text: str | None = None
    reasoning: str | None = None
    tool_names: list[str] | None = None
    tool_summary: str | None = None
    final_response: str | None = None
    assistant_messages: list[ContextMessage] | None = None
    tool_messages: list[ContextMessage] | None = None
    ordered_transcript: list[ContextMessage] | None = None
    steps: int = 0
    trace_id: str | None = None
    error: str | None = None
    total_usage: TokenUsage | None = None
    # Trusted terminal state/reason for ``done`` events (issue #42). Empty for
    # non-``done`` events. Consumers must treat an empty ``terminal_state`` on
    # a ``done`` event as ``unverified`` rather than as success.
    terminal_state: str = ""
    terminal_reason: str = ""


@dataclass(slots=True, frozen=True)
class _LoopRequest:
    """Normalized inputs for one streaming agent loop run."""

    user_message: str
    system_prompt: str
    user_parts: list[ContextPart] | None
    history_messages: list[ContextMessage] | None
    workspace_root: Path | None
    tools: list[ToolDefinition] | None
    provider: ChatProvider | None
    context_builder: ContextBuilder | None
    model: str | None
    stop_event: StopSignal | None
    session_id: str | None
    workspace_id: str | None
    provider_id: str | None
    origin: str
    sender_account_key: str
    # Chat address of the originating conversation ("" when unavailable), used
    # by the authorization gate to resolve chat-domain scoped tools.
    chat_address: str
    group_reply_first: bool = False
    work: WorkItem | None = None
    failover_candidates: tuple[RoutedModel, ...] = ()
    model_router: ModelRouter | None = None


@dataclass(slots=True)
class _LoopRuntime:
    """Mutable state shared by loop steps and terminal handlers."""

    request: _LoopRequest
    provider: ChatProvider
    context_builder: ContextBuilder
    trace: Trace | None
    recorder: RunRecorder
    effective_system_prompt: str
    history: list[ContextMessage]
    active_turn_messages: list[ContextMessage]
    active_prompt_messages: list[ContextMessage]
    outputs: ToolOutputWindow
    control: Control
    compaction: CompactionGuard | NativeCompaction
    active_model: str | None = None
    active_provider_id: str = ""
    prefix_tokens: int = 0
    measurement: InputMeasurement | None = None
    tool_messages: list[ContextMessage] = field(default_factory=list)
    assistant_messages: list[ContextMessage] = field(default_factory=list)
    total_usage: TokenUsage = field(default_factory=TokenUsage)
    pending: ProviderResponse | None = None
    revision: int = 0
    choices: tuple[Choice, ...] = ()
    attention_note: str = ""

    @property
    def step(self) -> int:
        return self.control.step

    @property
    def native_run(self) -> Any | None:
        return None if isinstance(self.control, PythonRun) else self.control


@dataclass(slots=True, frozen=True)
class _StepResponse:
    """Provider response plus its user-visible projections."""

    response: ProviderResponse
    has_batch: bool
    display: str
    reasoning: str | None


class AgentLoop:
    """Minimal agent loop with provider calls, tools, and stop conditions."""

    def __init__(
        self,
        *,
        provider: ChatProvider,
        context_builder: ContextBuilder,
        config: AgentLoopConfig | None = None,
        tool_executor: ToolExecutor | None = None,
        metrics: MetricsCollector | None = None,
        run_store: AgentRunStore | None = None,
        authorization: AuthorizationGate | None = None,
        loop_backend: Literal["python", "rust"] = "python",
    ) -> None:
        self._native = resolve_agent_native(loop_backend)
        self.provider = provider
        self.context_builder = context_builder
        self.config = config or AgentConfig()
        self.tool_executor = tool_executor
        self.metrics = metrics
        # Canonical run ledger (Phase 1). Defaults to a no-op store so the loop
        # can drive the recorder unconditionally; app.py passes a real store
        # when agent_runtime.canonical_ledger_enabled is true.
        self.run_store: AgentRunStore = run_store or NullAgentRunStore()
        # Phase A action-authorization gate. None ⇒ no gating (legacy). When
        # present, privileged tools (exec/message/workspace_write) require the
        # run's sender_account_key to be a declared admin. Decoupled from memory.
        self.authorization = authorization

    @property
    def loop_backend(self) -> str:
        return "rust" if self._native is not None else "python"

    async def run(
        self,
        *,
        user_message: str,
        system_prompt: str,
        user_parts: list[ContextPart] | None = None,
        history_messages: list[ContextMessage] | None = None,
        workspace_root: Path | None = None,
        tools: list[ToolDefinition] | None = None,
        provider: ChatProvider | None = None,
        context_builder: ContextBuilder | None = None,
        model: str | None = None,
        stop_event: asyncio.Event | None = None,
        provider_id: str | None = None,
        failover_candidates: Sequence[RoutedModel] | None = None,
        model_router: ModelRouter | None = None,
    ) -> AgentRunResult:
        """Run the agent loop until terminal assistant response is produced.

        Args:
            provider: Override provider for this call only.
            context_builder: Override context builder for this call only.
            model: Override model name for this call only.
        """
        async for event in self.run_stream(
            user_message=user_message,
            system_prompt=system_prompt,
            user_parts=user_parts,
            history_messages=history_messages,
            workspace_root=workspace_root,
            tools=tools,
            provider=provider,
            context_builder=context_builder,
            model=model,
            stop_event=stop_event,
            provider_id=provider_id,
            failover_candidates=failover_candidates,
            model_router=model_router,
        ):
            if event.type == "done":
                return AgentRunResult.from_done_event(event)
        return AgentRunResult(final_response="")

    async def run_stream(
        self,
        *,
        user_message: str,
        system_prompt: str,
        user_parts: list[ContextPart] | None = None,
        history_messages: list[ContextMessage] | None = None,
        workspace_root: Path | None = None,
        tools: list[ToolDefinition] | None = None,
        provider: ChatProvider | None = None,
        context_builder: ContextBuilder | None = None,
        model: str | None = None,
        stop_event: asyncio.Event | None = None,
        session_id: str | None = None,
        workspace_id: str | None = None,
        provider_id: str | None = None,
        origin: str = "",
        sender_account_key: str = "",
        chat_address: str = "",
        group_reply_first: bool = False,
        work: WorkItem | None = None,
        failover_candidates: Sequence[RoutedModel] | None = None,
        model_router: ModelRouter | None = None,
    ) -> AsyncIterator[LoopEvent]:
        """Run the agent loop, yielding :class:`LoopEvent` as progress happens.

        Text events are yielded immediately when the provider produces
        user-visible content — even when tool calls follow in the same turn.
        This lets callers stream progress without waiting for the full loop
        to complete.
        """
        request = _LoopRequest(
            user_message=user_message,
            system_prompt=system_prompt,
            user_parts=user_parts,
            history_messages=history_messages,
            workspace_root=workspace_root,
            tools=tools,
            provider=provider,
            context_builder=context_builder,
            model=model,
            stop_event=combine_stops(stop_event, work.stop) if work else stop_event,
            session_id=session_id,
            workspace_id=workspace_id,
            provider_id=provider_id,
            origin=origin,
            sender_account_key=sender_account_key,
            chat_address=chat_address,
            group_reply_first=group_reply_first,
            work=work,
            failover_candidates=tuple(failover_candidates or ()),
            model_router=model_router,
        )
        trace = self.metrics.new_trace() if self.metrics else None
        runtime = None
        driver = None
        cancelled = False

        # Never hold a ContextVar token across yield: the caller may resume
        # or close the stream in another task. SliceDriver tasks inherit the
        # scope at creation, including their resubmission callbacks.
        def scope() -> AbstractContextManager[None]:
            return trace_scope(trace.trace_id) if trace else nullcontext()

        try:
            with scope():
                runtime = await self._start_loop_runtime(request, trace)
                if work:
                    driver = SliceDriver(
                        f"work:{work.key}", partial(self._advance, runtime)
                    )
            try:
                terminal = False
                while not terminal:
                    with scope():
                        events, terminal = (
                            await driver.receive()
                            if driver
                            else await self._advance(runtime)
                        )
                    for event in events:
                        yield event
            except _StopRequested:
                with scope():
                    event = await self._stop_during_provider_event(runtime)
                yield event
            except ProviderError as exc:
                with scope():
                    event = await self._provider_error_event(runtime, exc)
                yield event
        except (asyncio.CancelledError, GeneratorExit):
            cancelled = True
            raise
        finally:
            with scope():
                await self._close_loop_runtime(
                    runtime, driver, trace, cancelled=cancelled
                )

    async def _close_loop_runtime(
        self,
        runtime: _LoopRuntime | None,
        driver: SliceDriver[LoopEvent] | None,
        trace: Trace | None,
        *,
        cancelled: bool,
    ) -> None:
        """Drain an interrupted provider/tool before closing its trace."""
        try:
            if driver:
                await driver.close()
        finally:
            # Normal terminal outcomes are already frozen before yield. Startup
            # failures can leave a trace even before a runtime exists.
            if trace is not None and trace.terminal_outcome is None:
                self._record_terminal_outcome(
                    trace=trace,
                    step=runtime.step if runtime else 0,
                    terminal_state="cancelled" if cancelled else "failed",
                    reason="cancelled" if cancelled else "unhandled",
                )
        if runtime is not None:
            if runtime.request.work:
                runtime.request.work.phase = Phase.FINISHED
            runtime.outputs.clear()
            await runtime.recorder.ensure_finalized()

    async def _advance(self, runtime: _LoopRuntime) -> tuple[list[LoopEvent], bool]:
        """Dispatch one state transition. Only a terminal transition ends the run."""
        request = runtime.request
        action = runtime.control.advance(
            request.stop_event is not None and request.stop_event.is_set()
        )
        if action == "tools":
            response = runtime.pending
            if response is None:
                raise RuntimeError("Missing pending tool batch")
            messages = await self._tool_batch(runtime, response)
            self.accept_batch(runtime, messages)
            return [
                LoopEvent(
                    type="tool_end", tool_summary=f"{len(messages)} tool(s) completed"
                )
            ], False

        if action == "terminal":
            state, _ = runtime.control.terminal()
            if state == "incomplete":
                return [await self._max_steps_event(runtime)], True
            if state != "cancelled":
                raise RuntimeError("Unexpected agent terminal action")
            return [
                await self._finish(runtime, self._latest_assistant_content(runtime))
            ], True
        if action not in ("model", "route"):
            raise RuntimeError("Invalid agent action")
        outcome = await self.step(runtime, route=action == "route")
        if outcome is None:
            return [], False
        response = outcome.response
        events = []
        # Tool preambles go stale when other people speak in between.
        if (outcome.display or outcome.reasoning) and not (
            request.work and response.tool_calls
        ):
            events.append(
                LoopEvent(
                    type="text",
                    text=outcome.display or None,
                    reasoning=outcome.reasoning,
                )
            )
        if not outcome.has_batch:
            events.append(
                await self._complete_without_tools(
                    runtime, response=response, display=outcome.display
                )
            )
            return events, True
        if self.tool_executor is None:
            raise RuntimeError("Provider requested tools but no tool executor is set")
        runtime.pending = response
        events.append(
            LoopEvent(
                type="tool_start", tool_names=[tc.name for tc in response.tool_calls]
            )
        )
        return events, False

    async def step(self, runtime: _LoopRuntime, *, route: bool) -> _StepResponse | None:
        """Commit one model decision. A routing handoff returns to the ready queue."""
        request = runtime.request
        work = request.work
        try:
            if work and not await work.acquire(request.stop_event):
                raise _StopRequested
            if request.stop_event is not None and request.stop_event.is_set():
                raise _StopRequested
            if work:
                await self._refresh_work(runtime, work)
                runtime.revision = work.revision
                if request.stop_event is not None and request.stop_event.is_set():
                    raise _StopRequested
            if (
                work
                and work.proactive
                and work.lane.attention.handled.ids().intersection(work.message_ids)
            ):
                response = ProviderResponse(content="")
            elif route:
                response = await self._group_reply(runtime)
            else:
                response = await self._call_loop_step(runtime)
            if response is None:
                runtime.control.replan(True)
                return None
            if work and runtime.revision != work.revision:
                # A correction won the race with generation. No stale tool call,
                # draft or orphan result may enter the new version.
                if response.usage:
                    runtime.total_usage = self._merge_usage(
                        runtime.total_usage, response.usage
                    )
                runtime.control.replan(False)
                return None
            if work and any(c.name == UPDATE_WORK for c in response.tool_calls):
                response = self._apply_work_choice(runtime, work, response)
                if response is None:
                    runtime.control.replan(False)
                    return None
            if work and work.held and not response.tool_calls:
                response = ProviderResponse(content="", usage=response.usage)
            # Check all IDs before publishing a decision to M4, the transcript
            # or a tool handler. A superseding revision can discard this proposal.
            if response.tool_calls:
                try:
                    runtime.control.respond(
                        [call.call_id for call in response.tool_calls]
                    )
                except ValueError as exc:
                    if exc.args != (DUPLICATE_CALL_ID,):
                        raise
                    if response.usage:
                        runtime.total_usage = self._merge_usage(
                            runtime.total_usage, response.usage
                        )
                    await runtime.recorder.provider_anomaly(
                        runtime.step, DUPLICATE_CALL_ID, response.finish_reason or ""
                    )
                    raise ProviderError(
                        DUPLICATE_CALL_ID, "Duplicate tool call ID"
                    ) from exc
            if work:
                from nahida_bot.core.task_runtime.native_lane import NativeSessionLane

                if isinstance(
                    work.lane, NativeSessionLane
                ) and not await work.lane.record_decision(
                    work, runtime.revision, response
                ):
                    if work.stop.is_set() or work.invalidated:
                        raise _StopRequested
                    runtime.control.replan(False)
                    return None
            if not response.tool_calls:
                runtime.control.respond([])
            outcome = self._consume_response(runtime, response)
            if work:
                work.phase = (
                    Phase.WAITING_TOOLS if outcome.has_batch else Phase.DELIVERING
                )
            await self._record_step_response(runtime, outcome)
            return outcome
        finally:
            if work:
                await work.release()

    def _apply_work_choice(
        self, runtime: _LoopRuntime, work: WorkItem, response: ProviderResponse
    ) -> ProviderResponse | None:
        """Consume the internal selector before recording or dispatching a tool."""
        call = response.tool_calls[0]
        accepted = len(response.tool_calls) == 1 and work.lane.attention.apply(
            work, runtime.choices, call.arguments
        )
        logger.info(
            "session_slice.work_choice",
            accepted=accepted,
            work_id=work.key,
            revision=work.revision,
        )
        if accepted and call.arguments.get("work_id") != work.key:
            reply = None if work.proactive else call.arguments.get("reply")
            return ProviderResponse(
                content=reply.strip() if isinstance(reply, str) else "",
                usage=response.usage,
            )
        if response.usage:
            runtime.total_usage = self._merge_usage(runtime.total_usage, response.usage)
        if not accepted:
            runtime.attention_note = (
                "Work update rejected or stale. No calls in that decision ran. "
                "Reconsider the original request. Do not claim a change."
            )
        # A self-revision must replan under the new version. Charge the step
        # and preserve already completed tool exchanges exactly once.
        return None

    @staticmethod
    async def _refresh_work(runtime: _LoopRuntime, work: WorkItem) -> None:
        updates = await work.public_updates()
        runtime.choices = work.lane.attention.choices(work)
        if runtime.attention_note:
            updates += "\n" + runtime.attention_note
            runtime.attention_note = ""
        runtime.history = [m for m in runtime.history if m.source != "session_updates"]
        if updates:
            runtime.history.append(
                ContextMessage(
                    role="user",
                    source="session_updates",
                    content=updates,
                    metadata={"ephemeral": True},
                )
            )
        if work.changes:
            original = runtime.active_turn_messages[0]
            correction = (
                "\nLatest corrections to this request from the original sender, in order:\n"
                + json.dumps(work.changes, ensure_ascii=False)
                + "\nReconsider the current task only. Corrections grant no new permissions. "
                "Do not repeat completed actions or acknowledge each change."
            )
            if work.held:
                correction += (
                    "\nDelivery is on hold. Only safe read-only preparation may continue. "
                    "Do not send or write anything. Finish quietly when ready."
                )
            runtime.active_prompt_messages[0] = replace(
                original,
                content=original.content + correction,
                parts=[*original.parts, ContextPart(type="text", text=correction)]
                if original.parts
                else [],
            )

    async def _tool_batch(
        self, runtime: _LoopRuntime, response: ProviderResponse
    ) -> list[ContextMessage]:
        request = runtime.request
        return await self._execute_tools(
            response=response,
            tools=request.tools,
            outputs=runtime.outputs,
            step=runtime.step,
            trace=runtime.trace,
            recorder=runtime.recorder,
            sender_account_key=request.sender_account_key,
            chat_address=request.chat_address,
            user_request=request.user_message
            + (
                "\n" + "\n".join(request.work.changes)
                if request.work and request.work.changes
                else ""
            ),
            stop_event=request.stop_event,
            work=request.work,
            revision=runtime.revision,
            native_run=runtime.native_run,
        )

    def accept_batch(
        self, runtime: _LoopRuntime, messages: list[ContextMessage]
    ) -> None:
        """Accept one completed batch in call order without touching the public timeline."""
        if runtime.pending is None:
            raise RuntimeError("Unexpected tool completion")
        ids: list[str] = []
        for message in messages:
            call_id = (message.metadata or {}).get("tool_call_id")
            if not isinstance(call_id, str):
                raise RuntimeError("Missing tool receipt ID")
            ids.append(call_id)
        runtime.control.accept(runtime.step, ids)
        work = runtime.request.work
        if work:
            from nahida_bot.core.task_runtime.native_lane import NativeSessionLane

            if isinstance(work.lane, NativeSessionLane):
                work.lane.accept_batch(work, len(messages))
        runtime.pending = None
        runtime.tool_messages.extend(messages)
        runtime.active_turn_messages.extend(messages)
        self._append_tool_previews(runtime, messages)
        logger.debug(
            "agent_loop.tools_executed",
            trace_id=runtime.trace.trace_id if runtime.trace else "",
            step=runtime.step,
            tool_call_count=len(messages),
            tool_message_count=len(messages),
            tool_message_sources=[m.source for m in messages],
        )

    @staticmethod
    def _append_tool_previews(
        runtime: _LoopRuntime, messages: list[ContextMessage]
    ) -> None:
        """Reserve the live request and a complete call/result batch before clipping."""
        if not messages:
            return
        builder = runtime.context_builder
        active = runtime.active_prompt_messages
        framing = builder._estimate_tokens(
            [active[0], active[-1], *(replace(m, content="") for m in messages)]
        )
        available = builder.budget.usable_tokens - runtime.prefix_tokens - framing
        share = available // len(messages)
        active.extend(runtime.outputs.project(m, share=share) for m in messages)

    async def _call_loop_step(self, runtime: _LoopRuntime) -> ProviderResponse | None:
        """Build one prompt, call the provider, and update in-memory state."""
        request = runtime.request
        tools = request.tools
        base = runtime.context_builder
        if runtime.choices and request.work:
            tools = [*(tools or []), work_selector(runtime.choices, request.work)]
            base = base.for_run(runtime.provider, tools)
        prefix = base.build_prefix(
            system_prompt=runtime.effective_system_prompt,
            workspace_root=request.workspace_root,
        )
        runtime.prefix_tokens = base._estimate_tokens(prefix)
        candidate = [*prefix, *runtime.history, *runtime.active_prompt_messages]
        estimate = base._estimate_tokens(candidate)
        delta = (
            runtime.measurement.correction(candidate)
            if runtime.measurement and base.budget.max_chars is None
            else 0
        )
        builder = base.calibrated(delta)
        if (
            estimate > builder.budget.soft_token_limit
            and await self._compact_loop_context(runtime, prefix, estimate)
        ):
            # A replacement is a new input, never stretch it with stale usage.
            builder = base
        prompt_messages = builder.build_context(
            system_prompt=runtime.effective_system_prompt,
            workspace_root=request.workspace_root,
            prefix_messages=prefix,
            history_messages=runtime.history,
            protected_messages=runtime.active_prompt_messages,
        )
        logger.debug(
            "agent_loop.context_built",
            trace_id=runtime.trace.trace_id if runtime.trace else "",
            step=runtime.step,
            message_count=len(prompt_messages),
            roles=[message.role for message in prompt_messages],
            sources=[message.source for message in prompt_messages],
            context_summary=self._message_summary(prompt_messages),
            usage_delta=delta,
            candidate_input_tokens=estimate + base.budget.tool_tokens + delta,
            model_override=runtime.active_model or "",
        )
        return await self._call_provider_with_retry(
            runtime=runtime,
            messages=prompt_messages,
            tools=tools,
            step=runtime.step,
            prefix=prefix,
            history=runtime.history,
            builder=base,
        )

    async def _group_reply(self, runtime: _LoopRuntime) -> ProviderResponse | None:
        """Answer conversational turns directly, or request the normal task loop.

        The routing function has no handler. Its only effect is to discard this
        draft and start a fresh task prompt with the original tool restrictions.
        No routing text, call IDs or synthetic results enter the transcript.
        """
        from nahida_bot.agent.group_reply import (
            GROUP_REPLY_INSTRUCTION,
            TASK_REQUEST,
            conversation_history,
            task_selector,
        )

        request = runtime.request
        tools = task_selector(request.tools)
        if runtime.choices and request.work:
            tools.append(work_selector(runtime.choices, request.work))
        builder = runtime.context_builder.for_run(runtime.provider, tools)
        system = runtime.effective_system_prompt + "\n\n" + GROUP_REPLY_INSTRUCTION
        prefix = builder.build_prefix(
            system_prompt=system, workspace_root=request.workspace_root
        )
        history = conversation_history(runtime.history)
        messages = builder.build_context(
            system_prompt=system,
            prefix_messages=prefix,
            history_messages=history,
            protected_messages=runtime.active_prompt_messages,
        )
        response = await self._call_provider_with_retry(
            runtime=runtime,
            messages=messages,
            tools=tools,
            step=0,
            prefix=prefix,
            history=history,
            builder=builder,
        )
        task = bool(response.tool_calls)
        logger.info(
            "agent_loop.group_reply",
            trace_id=runtime.trace.trace_id if runtime.trace else "",
            route="task" if task else "direct",
        )
        if not task or (
            runtime.choices and any(c.name == UPDATE_WORK for c in response.tool_calls)
        ):
            return response
        if not request.tools or any(
            c.name != TASK_REQUEST for c in response.tool_calls
        ):
            raise ProviderError("unexpected_group_tool", "Invalid group reply tool")
        if response.usage is not None:
            runtime.total_usage = self._merge_usage(runtime.total_usage, response.usage)
        return None

    def _consume_response(
        self, runtime: _LoopRuntime, response: ProviderResponse
    ) -> _StepResponse:
        if response.usage is not None:
            runtime.total_usage = self._merge_usage(
                runtime.total_usage,
                response.usage,
            )
        usage = runtime.total_usage
        logger.debug(
            "agent_loop.step_response",
            trace_id=runtime.trace.trace_id if runtime.trace else "",
            step=runtime.step,
            response_summary=self._provider_response_summary(response),
            total_input_tokens=usage.input_tokens,
            total_output_tokens=usage.output_tokens,
            total_cached_tokens=usage.cached_tokens,
            total_reasoning_tokens=usage.reasoning_tokens,
        )
        assistant_message = self._build_assistant_message(response)
        if assistant_message is not None:
            if runtime.active_provider_id and (
                assistant_message.reasoning_signature
                or assistant_message.has_redacted_thinking
                or "response_output" in (assistant_message.metadata or {})
            ):
                assistant_message = replace(
                    assistant_message,
                    metadata={
                        **(assistant_message.metadata or {}),
                        "reasoning_provider_id": runtime.active_provider_id,
                    },
                )
            runtime.assistant_messages.append(assistant_message)
            runtime.active_turn_messages.append(assistant_message)
            runtime.active_prompt_messages.append(assistant_message)
        return _StepResponse(
            response=response,
            has_batch=bool(response.tool_calls),
            display=self._display_content(response),
            reasoning=response.reasoning_content or None,
        )

    async def _compact_loop_context(
        self, runtime: _LoopRuntime, prefix: list[ContextMessage], estimate: int
    ) -> bool:
        """Compact the prompt projection without modifying the execution transcript."""
        from nahida_bot.agent.compaction import ModelCompactor, summary_message

        builder = runtime.context_builder
        budget = builder.budget
        guard = runtime.compaction
        if not budget.model_compaction_enabled or guard.stopped:
            return False
        router = runtime.request.model_router
        if router and router.is_cooling_down(
            runtime.active_provider_id,
            runtime.active_model or getattr(runtime.provider, "model", ""),
        ):
            return False
        groups = tool_transcript_groups(runtime.active_prompt_messages[1:])
        # Preserve the live user request and newest complete call/result group.
        older = [message for group in groups[:-1] for message in group]
        if not runtime.history and not older:
            return False
        live = [runtime.active_prompt_messages[0], *(groups[-1] if groups else [])]
        trace_id = runtime.trace.trace_id if runtime.trace else ""
        # A summary cannot make the current request or newest result smaller.
        if builder._estimate_tokens([*prefix, *live]) > budget.soft_token_limit:
            logger.debug(
                "context.compaction_skipped",
                trace_id=trace_id,
                step=runtime.step,
                reason="protected_input",
            )
            return False
        if not guard.begin(runtime.step, budget):
            logger.warning(
                "context.compaction_stopped",
                trace_id=trace_id,
                step=runtime.step,
                reason=guard.stopped,
                attempts=guard.attempts,
            )
            return False
        work = runtime.request.work
        if work:
            await work.release()
        summary = await ModelCompactor(builder).summarize(
            [*runtime.history, *older],
            provider=runtime.provider,
            model=runtime.active_model,
            stop_event=runtime.request.stop_event,
            work=work,
        )
        if work and not await work.acquire(runtime.request.stop_event):
            raise _StopRequested
        if summary is None:
            guard.summary_failed()
            return False
        replacement = summary_message(summary)
        before = estimate + budget.tool_tokens
        after = (
            builder._estimate_tokens([*prefix, replacement, *live]) + budget.tool_tokens
        )
        accepted = guard.evaluate(before, after, budget)
        logger.info(
            "context.compaction_evaluated",
            trace_id=trace_id,
            step=runtime.step,
            attempts=guard.attempts,
            before_tokens=before,
            after_tokens=after,
            saved_tokens=before - after,
            accepted=accepted,
            stop_reason=guard.stopped,
        )
        if not accepted:
            return False
        runtime.history = [replacement]
        runtime.active_prompt_messages = live
        runtime.measurement = None
        return True

    @staticmethod
    async def _record_step_response(
        runtime: _LoopRuntime,
        outcome: _StepResponse,
    ) -> None:
        response = outcome.response
        await runtime.recorder.assistant_output(
            step=runtime.step,
            content=outcome.display,
            finish_reason=response.finish_reason or "",
            tool_call_count=len(response.tool_calls),
            protocol_anomaly=response.tool_protocol_anomaly or "",
        )

    @staticmethod
    def _merge_usage(current: TokenUsage, update: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=current.input_tokens + update.input_tokens,
            output_tokens=current.output_tokens + update.output_tokens,
            cached_tokens=current.cached_tokens + update.cached_tokens,
            reasoning_tokens=current.reasoning_tokens + update.reasoning_tokens,
            cache_creation_tokens=(
                current.cache_creation_tokens + update.cache_creation_tokens
            ),
        )

    async def _start_loop_runtime(
        self, request: _LoopRequest, trace: Trace | None
    ) -> _LoopRuntime:
        """Resolve run-scoped dependencies, start the ledger, and seed messages."""
        active_provider = request.provider or self.provider
        active_builder = (request.context_builder or self.context_builder).for_run(
            active_provider, request.tools
        )
        provider_default_model = getattr(active_provider, "model", "")
        effective_system_prompt = self._system_prompt_with_tool_guidance(
            request.system_prompt,
            request.tools,
        )
        if self.authorization is not None and self.authorization.enabled:
            effective_system_prompt += "\n\n" + self.authorization.tool_guidance(
                request.sender_account_key,
                request.chat_address,
            )
        run_context = AgentRunContext(
            run_id=trace.trace_id if trace else uuid4().hex,
            trace_id=trace.trace_id if trace else "",
            session_id=request.session_id,
            workspace_id=request.workspace_id,
            provider_id=request.provider_id,
        )
        recorder = RunRecorder(self.run_store, run_context)
        await recorder.run_started(
            user_message=request.user_message,
            model=request.model or provider_default_model,
            api_family=getattr(active_provider, "api_family", ""),
        )
        self._log_loop_start(
            request,
            active_provider,
            trace,
            provider_default_model,
        )

        history = list(request.history_messages or [])
        active_turn_messages = [
            ContextMessage(
                role="user",
                source="user_input",
                content=request.user_message,
                parts=list(request.user_parts or []),
                metadata=(
                    {"run_origin": request.origin, "work_owner": request.work.owner}
                    if request.work
                    else {"run_origin": request.origin}
                    if request.origin
                    else None
                ),
            )
        ]
        logger.debug(
            "agent_loop.active_turn_started",
            trace_id=trace.trace_id if trace else "",
            history_count=len(history),
            protected_count=len(active_turn_messages),
            protected_roles=[message.role for message in active_turn_messages],
        )
        route = request.group_reply_first and self.config.group_reply_enabled
        control = (
            self._native.AgentRun(
                self.config.max_steps,
                route,
                self.config.retry_attempts,
                self.config.tool_retry_attempts,
            )
            if self._native is not None
            else PythonRun(self.config.max_steps, route)
        )
        return _LoopRuntime(
            control=control,
            compaction=NativeCompaction(control)
            if self._native is not None
            else CompactionGuard(),
            request=request,
            provider=active_provider,
            context_builder=active_builder,
            trace=trace,
            recorder=recorder,
            effective_system_prompt=effective_system_prompt,
            history=history,
            active_turn_messages=active_turn_messages,
            active_prompt_messages=list(active_turn_messages),
            active_model=request.model,
            active_provider_id=request.provider_id or "",
            outputs=ToolOutputWindow(
                active_builder.tokenizer,
                self.config,
                pageable=any(t.name == READ_OUTPUT for t in request.tools or ()),
            ),
        )

    def _log_loop_start(
        self,
        request: _LoopRequest,
        provider: ChatProvider,
        trace: Trace | None,
        provider_default_model: str,
    ) -> None:
        logger.debug(
            "agent_loop.run",
            trace_id=trace.trace_id if trace else "",
            origin=request.origin,
            provider_name=getattr(provider, "name", ""),
            provider_api_family=getattr(provider, "api_family", ""),
            provider_default_model=provider_default_model,
            model_override=request.model or "",
            max_steps=self.config.max_steps,
            provider_timeout_seconds=self.config.provider_timeout_seconds,
            tool_timeout_seconds=self.config.tool_timeout_seconds,
            history_count=len(request.history_messages or []),
            history_roles=[m.role for m in (request.history_messages or [])[:6]],
            history_sources=[m.source for m in (request.history_messages or [])[:6]],
            user_message_chars=len(request.user_message),
            system_prompt_chars=len(request.system_prompt),
            tool_count=len(request.tools or []),
            tool_names=[tool.name for tool in (request.tools or [])[:30]],
            user_part_types=[part.type for part in (request.user_parts or [])],
            stop_requested=(
                request.stop_event.is_set() if request.stop_event is not None else False
            ),
        )

    async def _finish(
        self,
        runtime: _LoopRuntime,
        final_response: str,
        *,
        finish_reason: str = "",
        protocol_anomaly: str = "",
        failure_code: str = "",
    ) -> LoopEvent:
        """Project the single owner verdict to metrics, ledger and stream."""
        state, reason = runtime.control.terminal()
        self._record_terminal_outcome(
            trace=runtime.trace,
            step=runtime.step,
            terminal_state=state,
            reason=reason,
            finish_reason=finish_reason,
            protocol_anomaly=protocol_anomaly,
        )
        await runtime.recorder.terminal(
            terminal_state=state,
            reason=reason,
            finish_reason=finish_reason,
            failure_code=failure_code,
        )
        return LoopEvent(
            type="done",
            final_response=final_response,
            assistant_messages=list(runtime.assistant_messages),
            tool_messages=list(runtime.tool_messages),
            ordered_transcript=list(runtime.active_turn_messages),
            steps=runtime.step,
            trace_id=runtime.trace.trace_id if runtime.trace else None,
            error="cancelled" if state == "cancelled" else failure_code or None,
            total_usage=runtime.total_usage,
            terminal_state=state,
            terminal_reason=reason,
        )

    async def _complete_without_tools(
        self,
        runtime: _LoopRuntime,
        *,
        response: ProviderResponse,
        display: str,
    ) -> LoopEvent:
        """Finalize a clean provider response that requested no more tools."""
        self._log_terminal_without_tool_calls(
            response=response,
            tools=runtime.request.tools,
            step=runtime.step,
            trace=runtime.trace,
        )
        protocol_anomaly = response.tool_protocol_anomaly or ""
        _, completion_reason = runtime.control.terminal()
        usage = runtime.total_usage
        logger.info(
            "agent_loop.run_completed",
            trace_id=runtime.trace.trace_id if runtime.trace else "",
            reason=completion_reason,
            final_response_preview=display[:200],
            terminal_state="completed",
            step=runtime.step,
            max_steps=self.config.max_steps,
            finish_reason=response.finish_reason or "",
            tool_call_count=0,
            protocol_anomaly=protocol_anomaly,
            total_input_tokens=usage.input_tokens,
            total_output_tokens=usage.output_tokens,
            total_cached_tokens=usage.cached_tokens,
            total_reasoning_tokens=usage.reasoning_tokens,
        )
        return await self._finish(
            runtime,
            display,
            finish_reason=response.finish_reason or "",
            protocol_anomaly=protocol_anomaly,
        )

    async def _max_steps_event(self, runtime: _LoopRuntime) -> LoopEvent:
        """Finalize a run that exhausted the configured step budget."""
        final_response = self._latest_assistant_content(runtime)
        usage = runtime.total_usage
        logger.warning(
            "agent_loop.run_completed",
            trace_id=runtime.trace.trace_id if runtime.trace else "",
            reason="max_steps_reached",
            final_response_preview=final_response[:200],
            terminal_state="incomplete",
            step=self.config.max_steps,
            max_steps=self.config.max_steps,
            assistant_message_count=len(runtime.assistant_messages),
            tool_message_count=len(runtime.tool_messages),
            total_input_tokens=usage.input_tokens,
            total_output_tokens=usage.output_tokens,
            total_cached_tokens=usage.cached_tokens,
            total_reasoning_tokens=usage.reasoning_tokens,
        )
        return await self._finish(runtime, final_response)

    async def _stop_during_provider_event(
        self,
        runtime: _LoopRuntime,
    ) -> LoopEvent:
        """Finalize a stop raised while the provider request was in flight."""
        runtime.control.interrupt(False)
        final_response = self._latest_assistant_content(runtime)
        logger.info(
            "agent_loop.run_completed",
            trace_id=runtime.trace.trace_id if runtime.trace else "",
            reason="cancelled",
            final_response_preview=final_response[:200],
            terminal_state="cancelled",
            step=runtime.step,
            max_steps=self.config.max_steps,
        )
        return await self._finish(runtime, final_response)

    async def _provider_error_event(
        self,
        runtime: _LoopRuntime,
        error: ProviderError,
    ) -> LoopEvent:
        """Finalize a provider failure with any earlier assistant fallback."""
        runtime.control.interrupt(True)
        logger.warning(
            "agent_loop.provider_error_abort",
            trace_id=runtime.trace.trace_id if runtime.trace else "",
            error_code=error.code,
            error=str(error),
            exc_info=True,
        )
        fallback = self._latest_assistant_content(runtime)
        usage = runtime.total_usage
        logger.warning(
            "agent_loop.run_completed",
            trace_id=runtime.trace.trace_id if runtime.trace else "",
            reason="provider_error",
            final_response_preview=fallback[:200],
            terminal_state="failed",
            step=runtime.step,
            max_steps=self.config.max_steps,
            error_code=error.code,
            total_input_tokens=usage.input_tokens,
            total_output_tokens=usage.output_tokens,
            total_cached_tokens=usage.cached_tokens,
            total_reasoning_tokens=usage.reasoning_tokens,
        )
        if not fallback:
            fallback = self.config.provider_error_template.format(code=error.code)
        return await self._finish(
            runtime,
            fallback,
            failure_code=error.code,
            protocol_anomaly=DUPLICATE_CALL_ID
            if error.code == DUPLICATE_CALL_ID
            else "",
        )

    @staticmethod
    def _latest_assistant_content(runtime: _LoopRuntime) -> str:
        if not runtime.assistant_messages:
            return ""
        return runtime.assistant_messages[-1].content

    def _record_terminal_outcome(
        self,
        *,
        trace: Trace | None,
        step: int,
        terminal_state: str,
        reason: str,
        finish_reason: str = "",
        tool_call_count: int = 0,
        protocol_anomaly: str = "",
    ) -> None:
        """Record terminal-outcome telemetry (agent-loop repair Phase 0).

        Pure observability: bumps metrics counters only. It never changes the
        emitted ``LoopEvent`` or the returned ``AgentRunResult`` — Phase 0 keeps
        today's behaviour identical and only makes *why* a run ended queryable.
        """
        if trace is None or self.metrics is None:
            return
        self.metrics.record_terminal_outcome(
            trace,
            step=step,
            terminal_state=terminal_state,
            reason=reason,
            finish_reason=finish_reason,
            tool_call_count=tool_call_count,
            protocol_anomaly=protocol_anomaly,
        )

    def _system_prompt_with_tool_guidance(
        self,
        system_prompt: str,
        tools: list[ToolDefinition] | None,
    ) -> str:
        if not tools or not self.config.tool_use_system_prompt:
            return system_prompt
        return f"{system_prompt.rstrip()}\n\n{self.config.tool_use_system_prompt}"

    @staticmethod
    def _messages_for_provider(
        messages: list[ContextMessage], provider_id: str, *, crossing: bool
    ) -> list[ContextMessage]:
        """Project signatures for the recipient without rewriting the ledger."""
        projected = []
        for message in messages:
            meta = message.metadata or {}
            owner = meta.get("reasoning_provider_id")
            foreign = owner != provider_id if owner else crossing
            if (
                foreign
                and message.role == "assistant"
                and (
                    message.reasoning_signature
                    or message.has_redacted_thinking
                    or "response_output" in meta
                )
            ):
                meta = dict(meta)
                for key in (
                    "reasoning_provider_id",
                    "reasoning_signature",
                    "has_redacted_thinking",
                    "response_id",
                    "response_output",
                ):
                    meta.pop(key, None)
                message = replace(
                    message,
                    reasoning_signature=None,
                    has_redacted_thinking=False,
                    metadata=meta or None,
                )
            projected.append(message)
        return projected

    @staticmethod
    def _build_call_candidates(
        runtime: _LoopRuntime,
        messages: list[ContextMessage],
        tools: list[ToolDefinition] | None,
    ) -> list[tuple[ChatProvider, str | None, str, RoutedModel | None]]:
        request = runtime.request
        active = (
            runtime.provider,
            runtime.active_model,
            runtime.active_provider_id,
            None,
        )
        if not request.failover_candidates:
            return [active]
        images = [
            p
            for m in messages
            for p in m.parts
            if p.type in ("image_base64", "image_url")
        ]
        require_tools = bool(tools) or any(
            m.role == "tool" or (m.metadata or {}).get("tool_calls") for m in messages
        )
        eligible = []
        first = None
        for route in request.failover_candidates:
            caps = route.slot.resolve_capabilities(route.effective_model)
            if require_tools and not caps.tool_calling:
                continue
            if images and (
                not caps.image_input
                or (caps.max_image_count > 0 and len(images) > caps.max_image_count)
                or any(
                    p.mime_type
                    and caps.supported_image_mime_types
                    and p.mime_type not in caps.supported_image_mime_types
                    for p in images
                )
                or (
                    caps.max_image_bytes > 0
                    and any(
                        len(p.data) * 3 // 4 - p.data.count("=") > caps.max_image_bytes
                        for p in images
                        if p.type == "image_base64"
                    )
                )
            ):
                continue
            if route.slot.provider is runtime.provider and route.effective_model == (
                runtime.active_model or route.slot.default_model
            ):
                first = route
                eligible.insert(0, route)
            else:
                eligible.append(route)
        if not eligible:
            raise ProviderError(
                "provider_incompatible", "No model supports this request"
            )
        router = request.model_router
        if router:
            ready = router.ready_candidates(
                eligible,
                foreground=request.origin
                not in {
                    "cron_trigger",
                    "proactive_join",
                },
            )
            if not ready:
                raise router.cooldown_error(eligible)
            eligible = ready
        return [
            (runtime.provider, runtime.active_model, item.slot.id, None)
            if item is first
            else (item.slot.provider, item.effective_model, item.slot.id, item)
            for item in eligible
        ]

    async def _call_provider_with_retry(
        self,
        *,
        runtime: _LoopRuntime,
        messages: list[ContextMessage],
        tools: list[ToolDefinition] | None,
        step: int,
        prefix: list[ContextMessage],
        history: list[ContextMessage],
        builder: ContextBuilder,
    ) -> ProviderResponse:
        request = runtime.request
        model_router, stop_event = request.model_router, request.stop_event
        trace, native_run = runtime.trace, runtime.native_run
        session_id, work = request.session_id, request.work
        candidates = self._build_call_candidates(runtime, messages, tools)
        candidate_idx = 0
        skipped_providers: set[str] = set()
        attempts = 0
        while True:
            attempts += 1
            cand_provider, cand_model, cand_provider_id, cand_routed = candidates[
                candidate_idx
            ]
            crossing = cand_provider is not (request.provider or self.provider)
            call_builder = builder
            if cand_routed is not None:
                slot = cand_routed.slot
                # The slot holds the neutral config. Account for both the target
                # context window and the actual tools, even on the first retry.
                caps = slot.resolve_capabilities(cand_model)
                call_builder = slot.context_builder.for_run(cand_provider, tools)
                call_builder.budget = call_builder.budget.for_model(caps)
                call_messages = call_builder.build_context(
                    system_prompt=runtime.effective_system_prompt,
                    prefix_messages=prefix,
                    history_messages=self._messages_for_provider(
                        history, slot.id, crossing=crossing
                    ),
                    protected_messages=self._messages_for_provider(
                        runtime.active_prompt_messages, slot.id, crossing=crossing
                    ),
                )
            else:
                call_messages = self._messages_for_provider(
                    messages, cand_provider_id, crossing=crossing
                )
            estimated_message_tokens = call_builder._estimate_tokens(call_messages)
            estimated_tool_tokens = call_builder.budget.tool_tokens
            t0 = time.perf_counter()
            try:
                effective_model = cand_model or getattr(cand_provider, "model", "")
                admitted = (
                    model_router.cooldown_state(cand_provider_id, effective_model)
                    if model_router
                    else None
                )
                request_id = str(uuid4())
                logger.debug(
                    "agent_loop.provider_call_start",
                    trace_id=trace.trace_id if trace else "",
                    request_id=request_id,
                    provider_name=getattr(cand_provider, "name", ""),
                    provider_api_family=getattr(cand_provider, "api_family", ""),
                    provider_default_model=getattr(cand_provider, "model", ""),
                    requested_model=cand_model or "",
                    effective_model=effective_model,
                    step=step,
                    attempt=attempts,
                    message_count=len(call_messages),
                    tool_count=len(tools or []),
                    roles=[m.role for m in call_messages],
                    sources=[m.source for m in call_messages],
                )
                response = await self._call_chat_interruptible(
                    cand_provider,
                    request_id=request_id,
                    messages=call_messages,
                    tools=tools,
                    timeout_seconds=self.config.provider_timeout_seconds,
                    model=cand_model,
                    stop_event=stop_event,
                    session_id=session_id,
                )
                logger.debug(
                    "agent_loop.provider_call_done",
                    trace_id=trace.trace_id if trace else "",
                    provider_name=getattr(cand_provider, "name", ""),
                    effective_model=effective_model,
                    step=step,
                    attempt=attempts,
                    latency_seconds=round(time.perf_counter() - t0, 3),
                    finish_reason=response.finish_reason or "",
                    tool_call_count=len(response.tool_calls),
                    content_chars=len(response.content or ""),
                    reasoning_chars=len(response.reasoning_content or ""),
                    refusal_chars=len(response.refusal or ""),
                    estimated_input_tokens=estimated_message_tokens
                    + estimated_tool_tokens,
                    estimated_message_tokens=estimated_message_tokens,
                    estimated_tool_tokens=estimated_tool_tokens,
                    usage_input_tokens=(
                        response.usage.input_tokens if response.usage else 0
                    ),
                    usage_output_tokens=(
                        response.usage.output_tokens if response.usage else 0
                    ),
                    usage_cached_tokens=(
                        response.usage.cached_tokens if response.usage else 0
                    ),
                    usage_cache_creation_tokens=(
                        response.usage.cache_creation_tokens if response.usage else 0
                    ),
                    usage_reasoning_tokens=(
                        response.usage.reasoning_tokens if response.usage else 0
                    ),
                    response_extra_keys=sorted(response.extra.keys()),
                    raw_response_summary=self._raw_response_summary(
                        response.raw_response
                    ),
                )
                if trace is not None and self.metrics is not None:
                    self.metrics.record_provider_call(
                        trace, step=step, latency_seconds=time.perf_counter() - t0
                    )
                if model_router is not None and cand_provider_id:
                    model_router.record_success(
                        cand_provider_id, effective_model, admitted=admitted
                    )
                if cand_routed is not None:
                    runtime.provider = cand_provider
                    runtime.active_model = cand_model
                    runtime.active_provider_id = cand_provider_id
                    runtime.context_builder = call_builder.for_run(
                        cand_provider, request.tools
                    )
                    runtime.outputs.count = call_builder.tokenizer.count_tokens
                    runtime.prefix_tokens = call_builder._estimate_tokens(prefix)
                    runtime.measurement = None
                if step:
                    runtime.measurement = InputMeasurement.capture(
                        call_messages,
                        estimated_message_tokens + estimated_tool_tokens,
                        response.usage,
                        getattr(cand_provider, "api_family", ""),
                    )
                return response
            except ProviderError as exc:
                if trace is not None and self.metrics is not None:
                    self.metrics.record_provider_call(
                        trace,
                        step=step,
                        latency_seconds=time.perf_counter() - t0,
                        error_code=exc.code,
                        retryable=exc.retryable,
                    )
                effective_model = cand_model or getattr(cand_provider, "model", "")
                cooldown = 0.0
                if (
                    model_router is not None
                    and cand_provider_id
                    and is_failover_eligible_error(exc)
                ):
                    cooldown = model_router.record_failure(
                        cand_provider_id, effective_model, exc
                    )
                if is_provider_wide_error(exc) and cand_provider_id:
                    skipped_providers.add(cand_provider_id)
                next_candidate_idx: int | None = None
                if is_failover_eligible_error(exc):
                    for idx in range(candidate_idx + 1, len(candidates)):
                        _, next_model, next_id, next_route = candidates[idx]
                        if next_id in skipped_providers:
                            continue
                        if model_router and model_router.is_cooling_down(
                            next_id,
                            next_route.effective_model if next_route else next_model,
                        ):
                            continue
                        next_candidate_idx = idx
                        break
                has_next_candidate = next_candidate_idx is not None
                # Never spend spare retries on the just-cooled last candidate.
                # Legacy calls without a router still respect explicit Retry-After.
                blocked = cooldown > 0 or (
                    isinstance(exc, ProviderRateLimitError)
                    and bool(exc.retry_after_seconds)
                )
                should_retry = has_next_candidate or (exc.retryable and not blocked)
                can_retry = should_retry and (
                    native_run.retry_model(attempts)
                    if native_run is not None
                    else attempts <= self.config.retry_attempts
                )
                logger.warning(
                    "agent_loop.provider_call_failed",
                    trace_id=trace.trace_id if trace else "",
                    provider_name=getattr(cand_provider, "name", ""),
                    provider_api_family=getattr(cand_provider, "api_family", ""),
                    requested_model=cand_model or "",
                    effective_model=effective_model,
                    step=step,
                    attempt=attempts,
                    max_attempts=self.config.retry_attempts + 1,
                    latency_seconds=round(time.perf_counter() - t0, 3),
                    error_code=exc.code,
                    error=str(exc),
                    retryable=exc.retryable,
                    will_retry=can_retry,
                    failover_available=has_next_candidate,
                    exc_info=not can_retry,
                )
                if not can_retry:
                    raise
                if next_candidate_idx is not None:
                    candidate_idx = next_candidate_idx
                    nxt_provider, nxt_model, nxt_provider_id, _ = candidates[
                        candidate_idx
                    ]
                    logger.warning(
                        "agent_loop.provider_failover",
                        trace_id=trace.trace_id if trace else "",
                        step=step,
                        attempt=attempts,
                        from_provider=cand_provider_id
                        or getattr(cand_provider, "name", ""),
                        from_model=effective_model,
                        to_provider=nxt_provider_id
                        or getattr(nxt_provider, "name", ""),
                        to_model=nxt_model or getattr(nxt_provider, "model", ""),
                        error_code=exc.code,
                        cooldown_seconds=round(cooldown, 1),
                    )
                    if stop_event is not None and stop_event.is_set():
                        raise _StopRequested
                    continue
                if work:
                    await work.release()
                if stop_event is not None:
                    # Honor a stop that arrived during the failed call, and make
                    # the backoff itself interruptible so /stop during retry is
                    # prompt (the sleep is otherwise a second uninterruptible
                    # await). wait_for returns early if stop fires first; a
                    # timeout means the backoff elapsed without a stop.
                    if stop_event.is_set():
                        raise _StopRequested
                    try:
                        await asyncio.wait_for(
                            stop_event.wait(),
                            timeout=self.config.retry_backoff_seconds,
                        )
                    except TimeoutError:
                        pass
                    if stop_event.is_set():
                        raise _StopRequested
                else:
                    await asyncio.sleep(self.config.retry_backoff_seconds)
                if work and not await work.acquire(stop_event):
                    raise _StopRequested
            except (Exception, asyncio.CancelledError):
                # A stop, task cancellation or non-ProviderError bypasses the
                # normal records. Exceptions inside the retry handler do not
                # enter this clause, so a failed attempt is never counted twice.
                if trace is not None:
                    trace.observe("provider_ms", time.perf_counter() - t0, failed=True)
                raise

    async def _call_chat_interruptible(
        self,
        provider: ChatProvider,
        *,
        request_id: str,
        messages: list[ContextMessage],
        tools: list[ToolDefinition] | None,
        timeout_seconds: float,
        model: str | None,
        stop_event: StopSignal | None,
        session_id: str | None = None,
    ) -> ProviderResponse:
        """Call ``provider.chat``, aborting mid-call if ``stop_event`` fires.

        Without this the provider HTTP request is a single uninterruptible
        await that dominates run wall-clock, so ``/stop`` only took effect
        after the call returned (production logs showed an 18.5s call where
        stop set 2s in was honored 16.8s late). Here the call is raced against
        ``stop_event.wait()``; if stop wins the in-flight task is cancelled
        (httpx aborts the request; the shared client survives per-request
        cancellation) and ``_StopRequested`` is raised so ``run_stream`` emits
        the cancelled ``done`` event with the partial turn. If the call wins,
        its result — or ``ProviderError`` — is returned/raised for the normal
        retry path.
        """
        request_context = ProviderRequestContext(
            session_id=session_id or "",
            request_id=request_id,
        )
        context_token = current_provider_request_context.set(request_context)
        try:
            if stop_event is not None and stop_event.is_set():
                raise _StopRequested
            chat_coro: Awaitable[ProviderResponse] = provider.chat(
                messages=messages,
                tools=tools,
                timeout_seconds=timeout_seconds,
                model=model,
            )
            if stop_event is None:
                return await chat_coro

            chat_task = asyncio.ensure_future(chat_coro)
            stop_task = asyncio.ensure_future(stop_event.wait())
            try:
                await asyncio.wait(
                    {chat_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
                )
            except asyncio.CancelledError:
                # The run task itself was cancelled; clean up both children.
                chat_task.cancel()
                stop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await chat_task
                with suppress(asyncio.CancelledError):
                    await stop_task
                raise

            if stop_event.is_set():
                chat_task.cancel()
                with suppress(asyncio.CancelledError):
                    await chat_task
                stop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await stop_task
                raise _StopRequested

            # Chat finished first; cancel the stop waiter and surface the result
            # (or ProviderError) for the retry path.
            stop_task.cancel()
            with suppress(asyncio.CancelledError):
                await stop_task
            return chat_task.result()
        except TimeoutError as exc:
            raise ProviderTimeoutError() from exc
        finally:
            current_provider_request_context.reset(context_token)

    def _log_terminal_without_tool_calls(
        self,
        *,
        response: ProviderResponse,
        tools: list[ToolDefinition] | None,
        step: int,
        trace: Trace | None,
    ) -> None:
        # TODO: This function is just used for debugging and should be removed
        # once we have more confidence in the tool calling signals from providers.
        content = self._display_content(response)
        tool_names = [tool.name for tool in tools or []]
        lowered = content.lower()
        looks_like_tool_promise = (
            "tool" in lowered
            or "工具" in content
            or "调用" in content
            or "我去" in content
            or "我来" in content
            or "让我" in content
            or "看一下" in content
            or "查一下" in content
            or "搜索" in content
            or "读取" in content
            or "检查" in content
            or "执行" in content
            or "运行" in content
            or "i will" in lowered
            or "i'll" in lowered
            or "let me" in lowered
            or "going to" in lowered
            or "check" in lowered
            or "search" in lowered
            or "look up" in lowered
            or "read " in lowered
            or "run " in lowered
            or any(name.lower() in lowered for name in tool_names)
        )
        finish_reason = response.finish_reason or ""
        finish_implies_tools = finish_reason in {"tool_calls", "tool_use"}
        log = (
            logger.warning
            if looks_like_tool_promise or finish_implies_tools
            else logger.debug
        )
        log(
            "agent_loop.terminal_without_tool_calls",
            trace_id=trace.trace_id if trace else "",
            step=step,
            finish_reason=finish_reason,
            content_preview=content[:200],
            available_tools=tool_names[:20],
            available_tool_count=len(tool_names),
            looks_like_tool_promise=looks_like_tool_promise,
            finish_implies_tools=finish_implies_tools,
            response_extra_keys=sorted(response.extra.keys()),
            raw_response_summary=self._raw_response_summary(response.raw_response),
        )

    def _build_assistant_message(
        self,
        response: ProviderResponse,
    ) -> ContextMessage | None:
        display_content = self._display_content(response)
        has_hidden_output = any(
            response.extra.get(key) is not None
            for key in (
                "response_id",
                "response_output",
                "generated_images",
                "builtin_tool_calls",
            )
        )
        if not display_content and not response.tool_calls and not has_hidden_output:
            return None

        metadata: dict[str, object] = {}
        if response.finish_reason is not None:
            metadata["finish_reason"] = response.finish_reason
        for key in (
            "response_id",
            "response_output",
            "generated_images",
            "builtin_tool_calls",
        ):
            value = response.extra.get(key)
            if value is not None:
                metadata[key] = value
        if response.tool_calls:
            metadata["tool_calls"] = [
                {
                    "id": tool_call.call_id,
                    "name": tool_call.name,
                    "arguments": tool_call.arguments,
                }
                for tool_call in response.tool_calls
            ]

        return ContextMessage(
            role="assistant",
            source="provider_response",
            content=display_content,
            metadata=metadata or None,
            reasoning=response.reasoning_content,
            reasoning_signature=response.reasoning_signature,
            has_redacted_thinking=response.has_redacted_thinking,
        )

    def _display_content(self, response: ProviderResponse) -> str:
        if response.content:
            return response.content

        generated = response.extra.get("generated_images")
        if isinstance(generated, list) and generated:
            return "[generated image available]"

        builtin_calls = response.extra.get("builtin_tool_calls")
        if isinstance(builtin_calls, list) and builtin_calls:
            return "[built-in tool output available]"

        if response.reasoning_content:
            return ""

        if response.refusal:
            return response.refusal

        response_shape = response.extra.get("response_shape")
        if isinstance(response_shape, dict):
            output_types = response_shape.get("output_types")
            if isinstance(output_types, list) and output_types:
                return "[empty response output received]"

        return ""

    def _raw_response_summary(
        self,
        raw_response: dict[str, object] | None,
    ) -> dict[str, object]:
        """Return a compact provider-native shape for diagnosing stop decisions."""
        if raw_response is None:
            return {}

        summary: dict[str, object] = {
            "keys": sorted(raw_response.keys())[:20],
        }

        choices = raw_response.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                message = first.get("message")
                summary["finish_reason"] = first.get("finish_reason")
                if isinstance(message, dict):
                    tool_calls = message.get("tool_calls")
                    summary["message_keys"] = sorted(message.keys())[:20]
                    summary["has_message_tool_calls"] = isinstance(tool_calls, list)
                    summary["message_tool_call_count"] = (
                        len(tool_calls) if isinstance(tool_calls, list) else 0
                    )

        output = raw_response.get("output")
        if isinstance(output, list):
            output_types: list[str] = []
            function_call_count = 0
            for item in output:
                if not isinstance(item, dict):
                    output_types.append(type(item).__name__)
                    continue
                item_type = item.get("type")
                output_types.append(
                    item_type if isinstance(item_type, str) else "<missing>"
                )
                if item_type == "function_call":
                    function_call_count += 1
            summary["status"] = raw_response.get("status")
            summary["output_types"] = output_types[:20]
            summary["function_call_count"] = function_call_count

        content = raw_response.get("content")
        if isinstance(content, list):
            block_types: list[str] = []
            tool_use_count = 0
            for block in content:
                if not isinstance(block, dict):
                    block_types.append(type(block).__name__)
                    continue
                block_type = block.get("type")
                block_types.append(
                    block_type if isinstance(block_type, str) else "<missing>"
                )
                if block_type == "tool_use":
                    tool_use_count += 1
            summary["stop_reason"] = raw_response.get("stop_reason")
            summary["content_block_types"] = block_types[:20]
            summary["tool_use_count"] = tool_use_count

        return summary

    async def _execute_tools(
        self,
        *,
        response: ProviderResponse,
        tools: list[ToolDefinition] | None,
        outputs: ToolOutputWindow | None = None,
        work: WorkItem | None = None,
        revision: int = 0,
        step: int = 0,
        trace: Trace | None = None,
        recorder: RunRecorder | None = None,
        sender_account_key: str = "",
        chat_address: str = "",
        user_request: str = "",
        stop_event: StopSignal | None = None,
        native_run: Any | None = None,
    ) -> list[ContextMessage]:
        if work:
            stop_event = combine_stops(stop_event, work.stop)
        definitions = self._index_tools(tools)
        logger.debug(
            "agent_loop.tool_batch_start",
            trace_id=trace.trace_id if trace else "",
            step=step,
            requested_tool_count=len(response.tool_calls),
            requested_tools=[
                {
                    "name": tool_call.name,
                    "call_id": tool_call.call_id,
                    "argument_keys": sorted(tool_call.arguments.keys()),
                    "argument_count": len(tool_call.arguments),
                }
                for tool_call in response.tool_calls
            ],
            registered_tool_count=len(definitions),
        )

        async def execute_one(index: int, tool_call: ToolCall) -> ContextMessage:
            token = current_output_window.set(
                outputs if tool_call.name == READ_OUTPUT else None
            )
            try:
                with tool_slot(step, index):
                    message = await dispatch(tool_call, index)
                if native_run is not None:
                    native_run.receipt(
                        step, index, (message.metadata or {}).get("tool_call_id")
                    )
                return message
            finally:
                current_output_window.reset(token)

        async def cancel_unstarted(index: int, tool_call: ToolCall) -> ContextMessage:
            result = self._cancelled_tool_result()
            if recorder is not None:
                await recorder.end_tool_call(
                    tool_call, result, attempt=0, phase="cancelled"
                )
            return self._build_tool_message(
                tool_call=tool_call, phase="cancelled", attempt=0, result=result
            )

        async def dispatch(tool_call: ToolCall, index: int) -> ContextMessage:
            validation_error = self._validate_tool_call(
                tool_call=tool_call, definitions=definitions
            )
            if (
                work
                and work.held
                and (
                    self.tool_executor is None
                    or not self.tool_executor.parallel_safe(tool_call)
                )
            ):
                validation_error = ToolExecutionResult.error(
                    code="delivery_held",
                    message="Delivery is on hold. Only read-only preparation is allowed.",
                    retryable=False,
                )
            if work and work.revision != revision:
                validation_error = ToolExecutionResult.error(
                    code="request_updated",
                    message="Request changed before dispatch. Reconsider the action.",
                    retryable=False,
                )
            if validation_error is not None:
                logger.warning(
                    "agent_loop.tool_call_rejected",
                    trace_id=trace.trace_id if trace else "",
                    step=step,
                    tool_name=tool_call.name,
                    tool_call_id=tool_call.call_id,
                    argument_keys=sorted(tool_call.arguments.keys()),
                    error_code=validation_error.error_code or "",
                    error_message=validation_error.error_message or "",
                )
                message = self._build_tool_message(
                    tool_call=tool_call,
                    phase="prepare_failed",
                    attempt=0,
                    result=validation_error,
                )
                if recorder is not None:
                    await recorder.end_tool_call(
                        tool_call, validation_error, attempt=0, phase="prepare_failed"
                    )
                return message

            if recorder is not None:
                await recorder.begin_tool_call(tool_call)
            result, attempt, phase = await self._execute_tool_with_lifecycle(
                tool_call,
                step=step,
                trace=trace,
                sender_account_key=sender_account_key,
                chat_address=chat_address,
                user_request=user_request,
                tool_description=definitions[tool_call.name].description,
                native_run=native_run,
                index=index,
                stop_event=stop_event,
                work=work,
                revision=revision,
            )
            message = self._build_tool_message(
                tool_call=tool_call,
                phase=phase,
                attempt=attempt,
                result=result,
            )
            if recorder is not None:
                await recorder.end_tool_call(
                    tool_call, result, attempt=attempt, phase=phase
                )
            return message

        # A tool may delegate via agent_spawn or the plugin API. Bind the
        # actual run's tool names only while dispatching, never across yields.
        with (
            restrict_delegation(allowlist=frozenset(definitions)),
            dispatch_context(
                work,
                revision,
                sender_account_key,
                chat_address,
                stop_event,
                response.tool_calls,
                self.authorization is not None,
                gate=lambda: self.authorization,
            ),
            self.tool_executor.batch_scope() if self.tool_executor else nullcontext(),
        ):
            return await execute_indexed_batch(
                response.tool_calls,
                execute=execute_one,
                cancel_unstarted=cancel_unstarted,
                stop=stop_event,
                parallel_safe=(
                    self.tool_executor.parallel_safe
                    if self.tool_executor
                    else lambda _: False
                ),
                limit=self.config.max_parallel_tools,
                native_run=native_run,
                step=step,
            )

    def _attach_allowed_chats(
        self,
        tool_call: ToolCall,
        *,
        sender_account_key: str,
        chat_address: str,
    ) -> ToolCall:
        """Attach the gate-derived allowed chat set to a scoped tool call.

        ``allowed_chats`` is loop-controlled: model-provided values are always
        discarded first, then the sender's domain set is attached for non-admin
        senders so scoped handlers can narrow corpus-wide reads (e.g.
        chat-history search without an explicit chat filter) to the sender's
        chat domain. Admin callers keep unrestricted access (no key attached).
        """
        if self.authorization is None:
            return tool_call
        arguments = {
            key: value
            for key, value in tool_call.arguments.items()
            if key != "allowed_chats"
        }
        if not self.authorization.is_admin(sender_account_key):
            arguments["allowed_chats"] = sorted(
                self.authorization.allowed_chats_for(chat_address)
            )
        return replace(tool_call, arguments=arguments)

    async def _execute_tool_with_lifecycle(
        self,
        tool_call: ToolCall,
        *,
        step: int = 0,
        trace: Trace | None = None,
        sender_account_key: str = "",
        chat_address: str = "",
        user_request: str = "",
        tool_description: str = "",
        native_run: Any | None = None,
        index: int = 0,
        stop_event: StopSignal | None = None,
        work: WorkItem | None = None,
        revision: int = 0,
    ) -> tuple[ToolExecutionResult, int, str]:
        if self.tool_executor is None:
            raise RuntimeError("Tool executor is not set")
        # begin_tool_call() may have suspended for a ledger commit. Do not
        # start an authorization review (possibly itself a model call) on stop.
        if stop_event is not None and stop_event.is_set():
            return self._cancelled_tool_result(), 0, "cancelled"
        # Phase A action-authorization: privileged tools require an admin
        # sender; chat-domain scoped tools require the target chat to share
        # the current chat's declared trust domain. Runs at the tool-dispatch
        # boundary, before any execution attempt. A denied call short-circuits
        # to a clean tool error the model can see; memory subsystem code is
        # never involved (decoupling, see authz module).
        if self.authorization is not None:
            # Lazy import avoids the loop → identity → plugins → loop cycle.
            from nahida_bot.identity.authorization import (
                ActionDenied,
                NotAuthorized,
                NotInChatScope,
                TOOL_SCOPE_CHAT_DOMAIN,
            )

            try:
                scope_mode = self.tool_executor.tool_scope(tool_call.name)
                await self.authorization.authorize_call(
                    tool_call.name,
                    sender_account_key,
                    tool_call.arguments,
                    requires_admin=self.tool_executor.tool_requires_admin(
                        tool_call.name
                    ),
                    scope=scope_mode,
                    chat_address=chat_address,
                    user_request=user_request,
                    tool_description=tool_description,
                )
                if scope_mode == TOOL_SCOPE_CHAT_DOMAIN:
                    tool_call = self._attach_allowed_chats(
                        tool_call,
                        sender_account_key=sender_account_key,
                        chat_address=chat_address,
                    )
            except (NotAuthorized, NotInChatScope, ActionDenied) as exc:
                error_code = (
                    exc.code if isinstance(exc, ActionDenied) else "not_authorized"
                )
                logger.warning(
                    "agent_loop.tool_not_authorized",
                    trace_id=trace.trace_id if trace else "",
                    step=step,
                    tool_name=tool_call.name,
                    sender_account_key=sender_account_key,
                    chat_address=chat_address,
                    error_code=error_code,
                )
                return (
                    ToolExecutionResult.error(
                        code=error_code,
                        message=(
                            f"{exc} The action was not executed. Do not retry "
                            "this tool with the same or similar arguments; "
                            "explain the specific reason or use an allowed "
                            "alternative such as search_files for reference "
                            "search or web_fetch for public pages. Do not call "
                            "network/configuration failures an admin requirement."
                        ),
                        retryable=False,
                    ),
                    0,
                    error_code,
                )
        max_attempts = max(1, self.config.tool_retry_attempts + 1)

        timeout_seconds = self.tool_executor.timeout_seconds(
            tool_call, self.config.tool_timeout_seconds
        )
        attempt = 0
        while True:
            attempt += 1
            t0 = time.perf_counter()
            logger.debug(
                "agent_loop.tool_call_start",
                trace_id=trace.trace_id if trace else "",
                step=step,
                tool_name=tool_call.name,
                tool_call_id=tool_call.call_id,
                attempt=attempt,
                max_attempts=max_attempts,
                timeout_seconds=timeout_seconds,
                argument_keys=sorted(tool_call.arguments.keys()),
                argument_count=len(tool_call.arguments),
            )
            try:
                raw_result = await self._execute_tool_attempt(
                    tool_call,
                    timeout_seconds=timeout_seconds,
                    stop_event=stop_event,
                    work=work,
                    revision=revision,
                )
                result = self._coerce_tool_result(raw_result)
            except asyncio.CancelledError:
                if trace is not None:
                    trace.observe("tool_ms", time.perf_counter() - t0, failed=True)
                raise
            except TimeoutError:
                result = ToolExecutionResult.error(
                    code="tool_timeout",
                    message=(f"Tool execution timed out after {timeout_seconds:.1f}s"),
                    retryable=False,
                )
                logger.warning(
                    "agent_loop.tool_call_timeout",
                    trace_id=trace.trace_id if trace else "",
                    step=step,
                    tool_name=tool_call.name,
                    tool_call_id=tool_call.call_id,
                    attempt=attempt,
                    timeout_seconds=timeout_seconds,
                )
            except Exception as exc:
                result = ToolExecutionResult.error(
                    code="tool_execution_exception",
                    message=f"Tool execution raised: {type(exc).__name__}",
                    retryable=False,
                    logs=[str(exc)],
                )
                logger.exception(
                    "agent_loop.tool_call_exception",
                    trace_id=trace.trace_id if trace else "",
                    step=step,
                    tool_name=tool_call.name,
                    tool_call_id=tool_call.call_id,
                    attempt=attempt,
                    error_type=type(exc).__name__,
                )

            if trace is not None and self.metrics is not None:
                self.metrics.record_tool_call(
                    trace,
                    step=step,
                    tool_name=tool_call.name,
                    latency_seconds=time.perf_counter() - t0,
                    success=not result.is_error,
                    error_code=result.error_code,
                    retryable=result.retryable,
                )

            if (
                result.is_error
                and result.retryable
                and (
                    native_run.retry_tool(step, index, attempt)
                    if native_run is not None
                    else attempt < max_attempts
                )
            ):
                delay = self.config.tool_retry_backoff_seconds
                if stop_event is not None and delay > 0:
                    # The next attempt checks stop before touching the tool.
                    # Wake early to record its paired cancellation immediately.
                    with suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                else:
                    await asyncio.sleep(delay)
                continue

            phase = (
                "cancelled"
                if result.error_code == "tool_cancelled"
                else "failed"
                if result.is_error
                else "completed"
            )
            logger.debug(
                "agent_loop.tool_call_done",
                trace_id=trace.trace_id if trace else "",
                step=step,
                tool_name=tool_call.name,
                tool_call_id=tool_call.call_id,
                attempt=attempt,
                phase=phase,
                success=not result.is_error,
                error_code=result.error_code or "",
                retryable=result.retryable,
                latency_seconds=round(time.perf_counter() - t0, 3),
                result_summary=self._tool_result_summary(result),
            )
            return result, attempt, phase

    @staticmethod
    def _cancelled_tool_result() -> ToolExecutionResult:
        return ToolExecutionResult.error(
            code="tool_cancelled",
            message="Tool stopped by request; completed external effects are not undone.",
            retryable=False,
        )

    async def _execute_tool_attempt(
        self,
        tool_call: ToolCall,
        *,
        timeout_seconds: float,
        stop_event: StopSignal | None,
        work: WorkItem | None = None,
        revision: int = 0,
    ) -> ToolExecutionResult:
        """Stop the tool locally while letting the outer run persist its transcript."""
        assert self.tool_executor is not None
        if stop_event is not None and stop_event.is_set():
            return self._cancelled_tool_result()
        executor = self.tool_executor

        async def execute() -> ToolExecutionResult:
            if stop_event is not None and stop_event.is_set():
                return self._cancelled_tool_result()
            if work is None:
                return await executor.execute(tool_call)
            # Recheck after authorization, retries and the side-effect barrier.
            # Cancelling a waiter must not start an obsolete command.
            token = group_tool_active.set(True)
            try:
                async with (
                    nullcontext()
                    if executor.parallel_safe(tool_call)
                    else work.lane.side_effects
                ):
                    if work.stop.is_set() or (
                        stop_event is not None and stop_event.is_set()
                    ):
                        return self._cancelled_tool_result()
                    if work.revision != revision:
                        return ToolExecutionResult.error(
                            code="request_updated",
                            message="Request changed before execution.",
                            retryable=False,
                        )
                    return await executor.execute(tool_call)
            finally:
                group_tool_active.reset(token)

        with deadline_scope(timeout_seconds):
            operation = asyncio.create_task(execute())
            stop = (
                asyncio.create_task(stop_event.wait())
                if stop_event is not None
                else None
            )
            try:
                if stop is None:
                    return await asyncio.wait_for(operation, timeout=timeout_seconds)
                done, _ = await asyncio.wait(
                    (operation, stop),
                    timeout=timeout_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if operation in done:
                    return operation.result()
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)
                if stop_event is not None and stop_event.is_set():
                    return self._cancelled_tool_result()
                raise TimeoutError
            finally:
                if not operation.done():
                    operation.cancel()
                if stop is not None:
                    stop.cancel()
                await asyncio.gather(
                    operation,
                    *([stop] if stop is not None else []),
                    return_exceptions=True,
                )

    def _coerce_tool_result(self, result: Any) -> ToolExecutionResult:
        if isinstance(result, ToolExecutionResult):
            return result

        # Backward compatibility: allow simple string-returning executors.
        return ToolExecutionResult.success(output=result)

    def _message_summary(
        self,
        messages: list[ContextMessage],
    ) -> list[dict[str, object]]:
        return [
            {
                "role": message.role,
                "source": message.source,
                "content_chars": len(message.content),
                "part_types": [part.type for part in message.parts],
                "has_reasoning": bool(message.reasoning),
                "metadata_keys": (
                    sorted(message.metadata.keys()) if message.metadata else []
                ),
            }
            for message in messages
        ]

    def _provider_response_summary(
        self,
        response: ProviderResponse,
    ) -> dict[str, object]:
        usage = response.usage
        return {
            "finish_reason": response.finish_reason or "",
            "content_chars": len(response.content or ""),
            "display_chars": len(self._display_content(response)),
            "reasoning_chars": len(response.reasoning_content or ""),
            "refusal_chars": len(response.refusal or ""),
            "tool_call_count": len(response.tool_calls),
            "tool_names": [tool_call.name for tool_call in response.tool_calls],
            "tool_call_ids": [tool_call.call_id for tool_call in response.tool_calls],
            "extra_keys": sorted(response.extra.keys()),
            "usage_input_tokens": usage.input_tokens if usage else 0,
            "usage_output_tokens": usage.output_tokens if usage else 0,
            "usage_cached_tokens": usage.cached_tokens if usage else 0,
            "usage_reasoning_tokens": usage.reasoning_tokens if usage else 0,
            "raw_response_summary": self._raw_response_summary(response.raw_response),
        }

    def _tool_result_summary(
        self,
        result: ToolExecutionResult,
    ) -> dict[str, object]:
        output = result.output
        if isinstance(output, str):
            output_summary: dict[str, object] = {
                "type": "str",
                "chars": len(output),
            }
        elif isinstance(output, dict):
            output_summary = {
                "type": "dict",
                "keys": sorted(str(key) for key in output.keys())[:30],
            }
        elif isinstance(output, list):
            output_summary = {
                "type": "list",
                "items": len(output),
            }
        elif output is None:
            output_summary = {"type": "none"}
        else:
            output_summary = {"type": type(output).__name__}

        return {
            "is_error": result.is_error,
            "error_code": result.error_code or "",
            "retryable": result.retryable,
            "log_count": len(result.logs),
            "log_chars": sum(len(log) for log in result.logs),
            "output": output_summary,
        }

    def _index_tools(
        self,
        tools: list[ToolDefinition] | None,
    ) -> dict[str, ToolDefinition]:
        if not tools:
            return {}
        return {tool.name: tool for tool in tools}

    def _validate_tool_call(
        self,
        *,
        tool_call: ToolCall,
        definitions: dict[str, ToolDefinition],
    ) -> ToolExecutionResult | None:
        definition = definitions.get(tool_call.name)
        if definition is None:
            return ToolExecutionResult.error(
                code="tool_not_registered",
                message=f"Tool '{tool_call.name}' is not registered",
                retryable=False,
            )

        schema = definition.parameters
        if not isinstance(schema, dict):
            return ToolExecutionResult.error(
                code="tool_schema_invalid",
                message=f"Tool '{tool_call.name}' schema must be an object",
                retryable=False,
            )

        schema_type = schema.get("type")
        if schema_type != "object":
            return ToolExecutionResult.error(
                code="tool_schema_invalid",
                message=f"Tool '{tool_call.name}' schema type must be object",
                retryable=False,
            )

        properties_raw = schema.get("properties", {})
        if not isinstance(properties_raw, dict):
            return ToolExecutionResult.error(
                code="tool_schema_invalid",
                message=f"Tool '{tool_call.name}' properties must be an object",
                retryable=False,
            )

        required_raw = schema.get("required", [])
        if not isinstance(required_raw, list) or not all(
            isinstance(item, str) for item in required_raw
        ):
            return ToolExecutionResult.error(
                code="tool_schema_invalid",
                message=f"Tool '{tool_call.name}' required must be a string array",
                retryable=False,
            )

        required_fields = set(required_raw)
        missing = [
            field for field in required_fields if field not in tool_call.arguments
        ]
        if missing:
            return ToolExecutionResult.error(
                code="tool_arguments_invalid",
                message=f"Tool '{tool_call.name}' missing required arguments: {', '.join(sorted(missing))}",
                retryable=False,
            )

        additional = schema.get("additionalProperties", True)
        if additional is False:
            extra_fields = [
                key for key in tool_call.arguments if key not in properties_raw
            ]
            if extra_fields:
                return ToolExecutionResult.error(
                    code="tool_arguments_invalid",
                    message=(
                        f"Tool '{tool_call.name}' has unsupported arguments: "
                        f"{', '.join(sorted(extra_fields))}"
                    ),
                    retryable=False,
                )

        for key, value in tool_call.arguments.items():
            property_schema = properties_raw.get(key)
            if not isinstance(property_schema, dict):
                continue

            expected_type = property_schema.get("type")
            if not isinstance(expected_type, str):
                continue

            if not self._matches_json_type(expected_type, value):
                return ToolExecutionResult.error(
                    code="tool_arguments_invalid",
                    message=(
                        f"Tool '{tool_call.name}' argument '{key}' type mismatch: "
                        f"expected {expected_type}"
                    ),
                    retryable=False,
                )

        return None

    def _matches_json_type(self, expected_type: str, value: object) -> bool:
        if expected_type == "string":
            return isinstance(value, str)
        if expected_type == "number":
            return isinstance(value, int | float) and not isinstance(value, bool)
        if expected_type == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if expected_type == "boolean":
            return isinstance(value, bool)
        if expected_type == "object":
            return isinstance(value, dict)
        if expected_type == "array":
            return isinstance(value, list)
        if expected_type == "null":
            return value is None
        return True

    def _build_tool_message(
        self,
        *,
        tool_call: ToolCall,
        phase: str,
        attempt: int,
        result: ToolExecutionResult,
    ) -> ContextMessage:
        payload = {
            "status": "error" if result.is_error else "ok",
            "output": result.output,
            "error": {
                "code": result.error_code,
                "message": result.error_message,
                "retryable": result.retryable,
            }
            if result.is_error
            else None,
            "logs": self._trim_logs(result.logs),
        }

        content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return ContextMessage(
            role="tool",
            source=f"tool_result:{tool_call.name}",
            content=content,
            metadata={
                "tool_call_id": tool_call.call_id,
                "tool_name": tool_call.name,
                "lifecycle": {
                    "phase": phase,
                    "attempt": attempt,
                },
            },
        )

    def _trim_logs(self, logs: list[str]) -> list[str]:
        if not logs:
            return []

        budget = max(0, self.config.max_tool_log_chars)
        if budget == 0:
            return []

        trimmed: list[str] = []
        used = 0
        for line in logs:
            remaining = budget - used
            if remaining <= 0:
                break

            snippet = line[:remaining]
            trimmed.append(snippet)
            used += len(snippet)

        return trimmed
