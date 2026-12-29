"""MessageRouter — bridges MessageReceived events to commands and AgentLoop."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict, deque
from contextlib import aclosing, contextmanager, nullcontext, suppress
from collections.abc import Callable, Iterator
from nahida_bot.core.task_runtime.dispatch import dispatch_guarded
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4
from weakref import WeakValueDictionary

import structlog

from nahida_bot.core.channel_registry import ChannelRegistry
from nahida_bot.core.chat_address import ChatAddress, SessionKey, classify_session_key
from nahida_bot.core.chat_address import address_from_inbound as _address_from_inbound
from nahida_bot.core.chat_mute import ChatMuteService
from nahida_bot.core.config import PendingMessagesConfig
from nahida_bot.core.task_runtime.attention import HandledMessages
from nahida_bot.core.task_runtime.effects import (
    Effect,
    EffectUnconfirmed,
    digest,
    fresh_operation,
)
from nahida_bot.core.task_runtime.permits import Boundary
from nahida_bot.core.task_runtime.slices import Phase, WorkItem
from nahida_bot.core.system_text import format_system_text
from nahida_bot.core.context import SessionContext, current_session
from nahida_bot.core.events import (
    AgentResponseRequested,
    AgentRunCancelled,
    AgentRunFinished,
    AgentRunPayload,
    AgentRunStarted,
    AgentStopRequested,
    EventBus,
    MessageObserved,
    MessagePayload,
    MessageReceived,
    MessageSending,
    MessageSent,
)
from nahida_bot.core.group_timeline import GroupRunInput, acknowledged_group_turn
from nahida_bot.core.message_batch import (
    batch_anchor,
    restore_pending_batch,
    take_pending_batch,
)
from nahida_bot.core.message_context import context_from_inbound
from nahida_bot.core.outbound import send_channel_message
from nahida_bot.core.performance.events import observe
from nahida_bot.core.response_policy import is_failed_response, should_notify_error
from nahida_bot.core.runtime_settings import runtime_settings_from_meta
from nahida_bot.core.sentinel import normalize_reply_text
from nahida_bot.identity.resolver import IdentityResolver
from nahida_bot.plugins.base import AttentionFrame, InboundMessage, OutboundMessage
from nahida_bot.plugins.commands import (
    CommandEntry,
    CommandHandlerResult,
    CommandMatcher,
    CommandRegistry,
    CommandResult,
)

if TYPE_CHECKING:
    from nahida_bot.agent.loop import AgentLoop, LoopEvent
    from nahida_bot.agent.memory.store import MemoryStore
    from nahida_bot.agent.providers.manager import ProviderManager
    from nahida_bot.core.events import EventContext, Subscription
    from nahida_bot.core.session_runner import SessionRunner
    from nahida_bot.core.temp_files import ManagedTempFileService
    from nahida_bot.workspace.manager import WorkspaceManager

logger = structlog.get_logger(__name__)

RouterStopMode = Literal["drain", "abort"]


@dataclass(slots=True)
class RouterConfig:
    """Configuration for the MessageRouter."""

    system_prompt: str = "You are a helpful assistant."
    max_history_turns: int = 200
    agent_enabled: bool = True
    command_timeout_seconds: float = 30.0
    command_timeout_message: str = "Command timed out. Please try again later."
    reply_to_inbound: bool = True
    show_reasoning: bool = False
    reasoning_max_chars: int = 2000
    group_context_enabled: bool = True
    enable_silent_reply: bool = True
    pending_messages: PendingMessagesConfig = field(
        default_factory=PendingMessagesConfig
    )
    group_time_slicing: bool = True
    group_max_active_runs: int = 4


@dataclass(slots=True, frozen=True)
class ReasoningDisplayConfig:
    """Effective reasoning display settings for one agent run."""

    show: bool
    max_chars: int


@dataclass(slots=True, frozen=True)
class _AgentDispatchRequest:
    """Immutable inputs for one background agent dispatch."""

    runner: SessionRunner
    inbound: InboundMessage
    session_id: str
    workspace_id: str | None
    stop_event: asyncio.Event
    work: WorkItem | None = None
    source_tag: str = "user_input"
    agent_instruction: str = ""
    reply_to_override: str | None = None
    group_attention: AttentionFrame | None = None
    attention_episode_id: str = ""
    inbound_batch: tuple[InboundMessage, ...] = ()
    received_tick: float | None = None


@dataclass(slots=True)
class _AgentDeliveryState:
    """Mutable delivery and terminal state accumulated from loop events."""

    last_sent: str = ""
    cancelled: bool = False
    crashed: bool = False
    done_error: str = ""
    terminal_state: str = ""
    first_ack: bool = False

    def record_reply(self, request: _AgentDispatchRequest, ack: str | None) -> None:
        if self.first_ack or not ack or request.received_tick is None:
            return
        self.first_ack = True
        observe("first_reply_ms", (time.perf_counter() - request.received_tick) * 1000)


@dataclass(slots=True, frozen=True)
class PendingMessage:
    """Accepted input awaiting this session's next run."""

    inbound: InboundMessage
    workspace_id: str | None
    source_tag: str = "user_input"
    agent_instruction: str = ""
    reply_to_override: str | None = None
    group_attention: AttentionFrame | None = None
    attention_episode_id: str = ""
    session_context: SessionContext | None = None
    parse_commands: bool = True
    batchable: bool = True
    queued_at: float = field(default_factory=time.monotonic)
    received_tick: float | None = None


class _RetiredReply(Exception):
    """The turn was superseded before dispatch."""


class _ReplyDeliveryFailed(Exception):
    """Channel failure. Do not append a second, contradictory Agent notice."""


def _retired(session_id: str) -> bool:
    ctx = current_session.get()
    return bool(
        ctx and ctx.session_id == session_id and ctx.retired and ctx.retired.is_set()
    )


class MessageRouter:
    """Bridges MessageReceived events to command handlers and the AgentLoop.

    Subscribes to ``MessageReceived`` at priority=0 (sync phase) so that
    command matching happens deterministically before any plugin async
    handlers run.
    """

    def __init__(
        self,
        event_bus: EventBus,
        command_registry: CommandRegistry,
        command_matcher: CommandMatcher,
        channel_registry: ChannelRegistry,
        runner: SessionRunner | None = None,
        workspace_manager: WorkspaceManager | None = None,
        config: RouterConfig | None = None,
        identity_resolver: IdentityResolver | None = None,
        chat_metadata_store: Any | None = None,
        temp_file_service: ManagedTempFileService | None = None,
        motion_planner: Any | None = None,
        mute_service: ChatMuteService | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._commands = command_registry
        self._matcher = command_matcher
        self._channels = channel_registry
        self._runner = runner
        self._workspace = workspace_manager
        self._config = config or RouterConfig()
        self._identity_resolver = identity_resolver
        self._chat_metadata_store = chat_metadata_store
        self._temp_file_service = temp_file_service
        self._motion_planner = motion_planner
        self._mute_service = mute_service
        self._subscription: Subscription | None = None
        self._observed_subscription: Subscription | None = None
        self._sent_subscription: Subscription | None = None
        self._agent_response_subscription: Subscription | None = None
        self._agent_stop_subscription: Subscription | None = None
        # Maps deterministic session key → active session id (for /new)
        # TODO(capacity): bound or page restored active-session overrides if
        # untrusted traffic can create many distinct chat keys.
        self._active_sessions: dict[str, str] = {}
        self._retirements: WeakValueDictionary[str, asyncio.Event] = (
            WeakValueDictionary()
        )
        # Per-session queues for messages arriving while agent is busy
        self._pending: dict[str, deque[PendingMessage]] = {}
        self._handled: OrderedDict[str, HandledMessages] = OrderedDict()
        self._stopping = False

    async def _build_session_context(
        self,
        inbound: InboundMessage,
        address: ChatAddress,
        session_id: str,
        workspace_id: str | None,
        *,
        actor_account_key: str = "",
        transport_address: str = "",
        conversation_id: str = "",
        reply_route: str = "",
        credential_id: str = "",
    ) -> SessionContext:
        """Construct the SessionContext for an inbound turn, with identity.

        Person fields remain optional; action authorization always receives the
        platform-authenticated account independently of identity resolution.
        """
        retired = self._retirements.setdefault(session_id, asyncio.Event())
        sender_account_key = ""
        from nahida_bot.identity.models import AccountKey
        from nahida_bot.identity.resolver import account_key_from_inbound

        authenticated_account_key = ""
        try:
            account = (
                AccountKey.parse(actor_account_key)
                if actor_account_key
                else account_key_from_inbound(inbound, address)
            )
            authenticated_account_key = str(account) if account is not None else ""
        except ValueError:
            # A malformed authenticated override must not fall back to an
            # unrelated synthetic inbound sender.
            logger.warning("router.invalid_actor_account_key")
        person_id: str | None = None
        if self._identity_resolver is not None:
            identity = await self._identity_resolver.resolve(
                inbound,
                address,
                session_id,
                account_key_override=actor_account_key,
            )
            if identity is not None:
                sender_account_key = identity.sender_account_key
                person_id = identity.person_id
        # Observe the chat's human-readable name (e.g. group title) for the
        # find_chat tool. Best-effort, never blocks message handling, and runs
        # regardless of identity being enabled — chat names are not identity.
        await self._observe_chat_name(inbound, address)
        return SessionContext(
            inbound_message=inbound,
            retired=retired,
            platform=inbound.platform,
            chat_id=inbound.chat_id,
            session_id=session_id,
            workspace_id=workspace_id,
            chat_address=address,
            user_id=inbound.user_id,
            sender_display_name=(
                inbound.sender_context.display_name
                if inbound.sender_context is not None
                else ""
            ),
            sender_account_key=sender_account_key,
            authenticated_account_key=authenticated_account_key,
            person_id=person_id,
            # Compatibility projection for traditional channel turns.  These
            # fields are explicit so non-channel transports (Desktop Node,
            # WebUI identities, future workers) no longer need to overload a
            # ChatAddress-shaped session id with unrelated responsibilities.
            transport_address=transport_address or address.chat_key,
            conversation_id=conversation_id or session_id,
            reply_route=reply_route or address.chat_key,
            credential_id=credential_id or sender_account_key,
        )

    async def _observe_chat_name(
        self,
        inbound: InboundMessage,
        address: ChatAddress,
    ) -> None:
        """Record the chat's display name for fuzzy name→ChatAddress lookup.

        Best-effort: any failure is swallowed so message handling never depends
        on it. Only typed chats with a non-empty name are recorded.
        """
        store = self._chat_metadata_store
        if store is None:
            return
        ctx = inbound.chat_context
        name = ctx.display_name if ctx is not None else ""
        if not name or not address.is_typed:
            return
        try:
            await store.observe(
                address.chat_key,
                platform=address.channel,
                target_type=address.target_type,
                target_id=address.target_id,
                display_name=name,
            )
        except Exception:
            logger.debug(
                "router.chat_name_observe_failed",
                chat_address=address.chat_key,
            )

    @property
    def agent(self) -> AgentLoop | None:
        """The agent loop, if configured."""
        return self._runner.agent if self._runner is not None else None

    @agent.setter
    def agent(self, value: AgentLoop | None) -> None:
        if self._runner is not None:
            self._runner.agent = value

    @property
    def memory(self) -> MemoryStore | None:
        """The memory store, if configured."""
        return self._runner.memory if self._runner is not None else None

    @memory.setter
    def memory(self, value: MemoryStore | None) -> None:
        if self._runner is not None:
            self._runner.memory = value

    @property
    def provider_manager(self) -> ProviderManager | None:
        """The provider manager, if configured."""
        return self._runner.provider_manager if self._runner is not None else None

    @provider_manager.setter
    def provider_manager(self, value: ProviderManager | None) -> None:
        if self._runner is not None:
            self._runner.provider_manager = value

    async def start(self) -> None:
        """Subscribe to MessageReceived events and restore session overrides."""
        self._stopping = False
        self._subscription = self._event_bus.subscribe(
            MessageReceived,
            self._handle_message_received,
            priority=0,
            timeout=120.0,
        )
        self._observed_subscription = self._event_bus.subscribe(
            MessageObserved,
            self._handle_message_observed,
            priority=0,
            timeout=30.0,
        )
        self._sent_subscription = self._event_bus.subscribe(
            MessageSent, self._handle_message_sent, priority=0, timeout=30.0
        )
        self._agent_response_subscription = self._event_bus.subscribe(
            AgentResponseRequested,
            self._handle_agent_response_requested,
            priority=0,
            timeout=120.0,
        )
        self._agent_stop_subscription = self._event_bus.subscribe(
            AgentStopRequested,
            self._handle_agent_stop_requested,
            priority=0,
            timeout=30.0,
        )
        await self.restore_active_sessions()
        logger.info("message_router.started")

    async def stop(
        self,
        *,
        mode: RouterStopMode = "drain",
        abort_event: asyncio.Event | None = None,
        abort_timeout_seconds: float = 5.0,
    ) -> None:
        """Unsubscribe from events and stop active routing work.

        ``drain`` preserves the previous behavior: wait for active agent runs to
        finish naturally. ``abort`` requests stop on active runs, then cancels
        stragglers after a short grace period. Supplying ``abort_event`` lets a
        second shutdown signal promote a drain into an abort while this method is
        already waiting.
        """
        self._stopping = True
        if self._subscription is not None:
            self._subscription.unsubscribe()
            self._subscription = None
        if self._observed_subscription is not None:
            self._observed_subscription.unsubscribe()
            self._observed_subscription = None
        if self._agent_response_subscription is not None:
            self._agent_response_subscription.unsubscribe()
            self._agent_response_subscription = None
        if self._agent_stop_subscription is not None:
            self._agent_stop_subscription.unsubscribe()
            self._agent_stop_subscription = None

        # Wait for active agent runs to finish, then cancel stragglers
        if self._runner is not None:
            await self._stop_active_runs(
                mode=mode,
                abort_event=abort_event,
                abort_timeout_seconds=abort_timeout_seconds,
            )
        if self._sent_subscription is not None:
            self._sent_subscription.unsubscribe()
            self._sent_subscription = None

        self._pending.clear()
        logger.info("message_router.stopped")

    @property
    def active_agent_run_count(self) -> int:
        """Return the number of active agent run tasks."""
        if self._runner is None:
            return 0
        return sum(
            1 for run in self._runner.run_tracker.all_runs if not run.task.done()
        )

    async def _stop_active_runs(
        self,
        *,
        mode: RouterStopMode,
        abort_event: asyncio.Event | None,
        abort_timeout_seconds: float,
    ) -> None:
        runner = self._runner
        if runner is None:
            return

        tracker = runner.run_tracker
        runs = [run for run in tracker.all_runs if not run.task.done()]
        if not runs:
            return

        if mode == "abort":
            await self._abort_active_runs(
                abort_timeout_seconds=abort_timeout_seconds,
            )
            return

        abort_requested = await self._wait_for_active_runs_or_abort(
            [run.task for run in runs],
            abort_event=abort_event,
        )
        if abort_requested:
            await self._abort_active_runs(
                abort_timeout_seconds=abort_timeout_seconds,
            )

    async def _wait_for_active_runs_or_abort(
        self,
        tasks: list[asyncio.Task[None]],
        *,
        abort_event: asyncio.Event | None,
    ) -> bool:
        if not tasks:
            return False
        if abort_event is None:
            await asyncio.gather(*tasks, return_exceptions=True)
            return False

        abort_task = asyncio.create_task(abort_event.wait())
        pending_tasks = {task for task in tasks if not task.done()}
        abort_requested = False
        try:
            while pending_tasks and not abort_requested:
                done, _ = await asyncio.wait(
                    [*pending_tasks, abort_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if abort_task in done and abort_event.is_set():
                    abort_requested = True
                    break
                pending_tasks.difference_update(done)
        finally:
            abort_task.cancel()
            with suppress(asyncio.CancelledError):
                await abort_task

        if not abort_requested:
            await asyncio.gather(*tasks, return_exceptions=True)
        return abort_requested

    async def _abort_active_runs(self, *, abort_timeout_seconds: float) -> None:
        runner = self._runner
        if runner is None:
            return

        tracker = runner.run_tracker
        runs = [run for run in tracker.all_runs if not run.task.done()]
        if not runs:
            return

        for run in runs:
            run.stop_event.set()

        tasks = [run.task for run in runs if not run.task.done()]
        if tasks and abort_timeout_seconds > 0:
            _, pending = await asyncio.wait(tasks, timeout=abort_timeout_seconds)
        else:
            pending = set(tasks)

        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

        await asyncio.gather(*tasks, return_exceptions=True)

    def _handled_messages(self, session_id: str) -> HandledMessages:
        recent = self._handled.setdefault(session_id, HandledMessages())
        self._handled.move_to_end(session_id)
        if len(self._handled) > 128:
            self._handled.popitem(last=False)
        return recent

    def _can_join(self, session_id: str) -> bool:
        if self._stopping or self._pending.get(session_id) or not self._runner:
            return False
        runs = self._runner.run_tracker.runs_for(session_id)
        return not runs or (
            self._config.group_time_slicing
            and len(runs) < self._config.group_max_active_runs
            and all(
                run.work is not None
                and not run.work.proactive
                and run.work.can_change
                and run.work.phase == Phase.WAITING_TOOLS
                for run in runs
            )
        )

    def get_session_run_status(self, session_id: str) -> dict[str, Any]:
        """Return the current agent run status for a session.

        Returns a dict with keys:
        - active: bool
        - state: "running" | "done" | "cancelled" | "crashed" | "idle"
        - elapsed_seconds: float (only when active)
        - error: str (only when crashed)
        - pending_messages: int
        """
        result: dict[str, Any] = {
            "active": False,
            "state": "idle",
            "pending_messages": 0,
        }

        pending = self._pending.get(session_id)
        if pending:
            result["pending_messages"] = len(pending)
        result["can_join"] = self._can_join(session_id)
        result["proactive_active"] = False
        if session_id in self._handled:
            recent = self._handled[session_id]
            result["handled_message_ids"] = sorted(recent.ids())
            result["updated_message_ids"] = sorted(recent.ids(applied_only=True))

        if self._runner is None:
            return result

        run = self._runner.run_tracker.get(session_id)
        if run is None:
            return result

        result["active"] = True
        if run.work:
            works = [
                r.work for r in self._runner.run_tracker.runs_for(session_id) if r.work
            ]
            result["active_work_count"] = len(works)
            result["proactive_active"] = any(w.proactive for w in works)
            result["group_work"] = [
                {"message_id": mid, "phase": w.phase.value}
                for w in works
                if not w.proactive and w.can_change
                for mid in w.message_ids
                if mid
            ]
            result["ready_decisions"] = run.work.lane.queued
        result["elapsed_seconds"] = round(time.monotonic() - run.started_at, 1)

        task = run.task
        if task.cancelled():
            result["state"] = "cancelled"
        elif task.done():
            exc = task.exception()
            if exc is not None:
                result["state"] = "crashed"
                result["error"] = f"{type(exc).__name__}: {exc}"
            else:
                result["state"] = "done"
        else:
            result["state"] = "running"

        return result

    def _persist_override(self, key: str, session_id: str) -> None:
        """Fire-and-forget persist of the session override."""
        memory = self.memory
        if memory is None:
            return

        async def _do_persist() -> None:
            try:
                await memory.persist_active_session(key, session_id)
            except Exception:
                logger.warning("router.persist_override_failed", key=key, exc_info=True)

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_do_persist())
        except RuntimeError:
            pass

    async def restore_active_sessions(self) -> None:
        """Load persisted session overrides from the memory store."""
        memory = self.memory
        if memory is None:
            return
        try:
            overrides = await memory.load_active_sessions()
            if overrides:
                self._active_sessions.update(overrides)
                legacy_keys = [
                    key
                    for key in overrides
                    if classify_session_key(key).startswith("legacy")
                ]
                if legacy_keys:
                    logger.warning(
                        "router.restored_legacy_sessions",
                        count=len(legacy_keys),
                        keys=legacy_keys,
                    )
                logger.info(
                    "router.restored_sessions",
                    count=len(overrides),
                    keys=list(overrides.keys()),
                )
        except Exception:
            logger.warning("router.restore_sessions_failed", exc_info=True)

    def get_active_session_id(self, address: ChatAddress) -> str:
        """Return the active session ID for a chat.

        Typed addresses prefer typed session overrides. Unknown addresses are
        accepted only for historical lookups and resolve through their legacy
        key without creating new state.
        """
        typed_key = address.chat_key
        active = self._active_sessions.get(typed_key)
        if active is None:
            # Historical overrides are read-only compatibility data.
            active = self._active_sessions.get(address.legacy_key)
        if active is None:
            active = typed_key if address.is_typed else address.legacy_key
        has_override = (
            typed_key in self._active_sessions
            or address.legacy_key in self._active_sessions
        )

        logger.debug(
            "router.resolve_session",
            typed_key=typed_key,
            active_session_id=active,
            has_override=has_override,
        )
        return active

    def set_active_session(self, address: ChatAddress, session_id: str) -> None:
        """Switch the active session for a chat (used by /new).

        New overrides must be keyed by an explicitly typed address.
        """
        if not address.is_typed:
            raise ValueError("Cannot set an active session for an untyped address")
        key = address.chat_key
        old = self.get_active_session_id(address)

        # /new switches the chat to a fresh session. If a run is still in
        # flight on the previous session, stop it so its (now-stale) answer
        # doesn't land in the old chat after the switch. request_stop is a
        # no-op when nothing is active; both checks are sync with no await
        # between them. request_stop only signals — the loop's interruptible
        # provider call does the actual abort and still persists the partial
        # turn (#28).
        if old != session_id:
            self.invalidate_session(old)

        self._active_sessions[key] = session_id
        self._persist_override(key, session_id)
        logger.debug(
            "router.set_active_session",
            key=key,
            old_session_id=old,
            new_session_id=session_id,
        )

    def invalidate_session(self, session_id: str) -> None:
        """Retire in-flight inputs and queued deliveries on reset or session switch."""
        retired = self._retirements.pop(session_id, None)
        if retired is not None:
            retired.set()
        self._pending.pop(session_id, None)
        if self._runner:
            self._runner.run_tracker.request_stop(session_id, invalidate=True)

    async def _handle_message_received(
        self, event: MessageReceived, ctx: EventContext
    ) -> None:
        """Core dispatch logic: command first, then agent."""
        received_tick = time.perf_counter()
        inbound: InboundMessage = event.payload.message
        address = _address_from_inbound(inbound)
        session_id = self.get_active_session_id(address)
        source_tag = "user_input"
        reply_to_override: str | None = None
        if event.source.startswith("node:"):
            requested_session_id = event.payload.session_id.strip()
            try:
                requested_session = SessionKey.parse(requested_session_id)
            except ValueError as exc:
                raise ValueError(f"invalid node session_id: {exc}") from exc
            if not requested_session.address.is_typed:
                raise ValueError("node session_id must use a typed chat address")
            if requested_session.address != address:
                raise ValueError(
                    "node session_id does not match the input chat address"
                )
            session_id = requested_session_id
            source_tag = "node"
            # The synthetic node message id does not exist on the external
            # channel and must never be used as a reply/quote target.
            reply_to_override = ""
        logger.debug(
            "router.message_received",
            source=event.source,
            payload_session_id=event.payload.session_id,
            active_session_id=session_id,
            chat_address=str(address),
            **_inbound_log_fields(inbound),
        )
        workspace_id = self._resolve_workspace_id()

        # Set session context so tool handlers can access it
        session_ctx = await self._build_session_context(
            inbound,
            address,
            session_id,
            workspace_id,
            actor_account_key=event.payload.actor_account_key,
            transport_address=event.payload.transport_address,
            conversation_id=event.payload.conversation_id,
            reply_route=event.payload.reply_route,
            credential_id=event.payload.credential_id,
        )
        token = current_session.set(session_ctx)
        try:

            async def route() -> None:
                await self._dispatch_message(
                    inbound,
                    session_id,
                    workspace_id,
                    source_tag=source_tag,
                    reply_to_override=reply_to_override,
                    received_tick=received_tick if source_tag == "user_input" else None,
                )

            store = (
                self._channels.coordination_store
                if isinstance(self._channels, ChannelRegistry)
                else None
            )
            if store is None or not inbound.message_id:
                await route()
                return
            # Only a transport-provided credential is stable across identity
            # configuration changes. Sender identity belongs in the fingerprint.
            credential = event.payload.credential_id
            operation = Effect(
                digest("inbound", address.chat_key, credential, source_tag),
                digest(inbound.message_id),
                digest(
                    session_ctx.actor_account_key,
                    inbound.user_id,
                    inbound.text,
                    inbound.reply_to,
                ),
            )
            try:
                if not credential and session_ctx.actor_account_key:
                    # M4 initially used the resolved sender as a fallback. These
                    # historical keys are read-only. New arrivals race only on
                    # the canonical key in begin_effect's transaction.
                    previous = await store.get_effect(
                        scope=digest(
                            "inbound",
                            address.chat_key,
                            session_ctx.actor_account_key,
                            source_tag,
                        ),
                        operation_id=operation.operation_id,
                        fingerprint=operation.fingerprint,
                    )
                    if previous is not None:
                        return
                async with operation.issue(store, "route_input") as attempt:
                    if attempt.receipt:
                        return
                    if _retired(session_id):
                        attempt.receipt = "superseded"
                        return
                    attempt.started = True
                    await route()
                    # This acknowledges routing only. A queued input has not yet
                    # produced a model result or a channel receipt.
                    attempt.receipt = "routed"
            except EffectUnconfirmed:
                logger.warning("router.input_awaiting_reconciliation")
        finally:
            current_session.reset(token)

    async def _handle_message_observed(
        self, event: MessageObserved, ctx: EventContext
    ) -> None:
        """Persist an observed-only inbound message without running the agent."""
        received = time.perf_counter()
        runner = self._runner
        inbound = _with_received_at(
            event.payload.message, event.occurred_at.timestamp()
        )
        address = _address_from_inbound(inbound)
        session_id = self.get_active_session_id(address)
        muted = await self._check_chat_mute(inbound, session_id)
        if runner is None or (not self._config.group_context_enabled and not muted):
            logger.debug(
                "router.observed_skipped",
                reason=("no_runner" if runner is None else "group_context_disabled"),
                source=event.source,
                payload_session_id=event.payload.session_id,
            )
            return

        if not inbound.is_group and not muted:
            logger.debug(
                "router.observed_skipped",
                reason="not_group",
                source=event.source,
                payload_session_id=event.payload.session_id,
                **_inbound_log_fields(inbound),
            )
            return

        workspace_id = self._resolve_workspace_id()
        logger.debug(
            "router.observed_received",
            source=event.source,
            payload_session_id=event.payload.session_id,
            active_session_id=session_id,
            chat_address=str(address),
            **_inbound_log_fields(inbound),
        )
        session_ctx = await self._build_session_context(
            inbound,
            address,
            session_id,
            workspace_id,
            actor_account_key=event.payload.actor_account_key,
            transport_address=event.payload.transport_address,
            conversation_id=event.payload.conversation_id,
            reply_route=event.payload.reply_route,
            credential_id=event.payload.credential_id,
        )
        token = current_session.set(session_ctx)
        try:
            await runner.persist_observed_message(
                inbound=inbound,
                session_id=session_id,
                workspace_id=workspace_id,
            )
            run = runner.run_tracker.get(session_id)
            if run and run.work and not muted and self.memory is not None:
                run.work.lane.attention.observe(inbound, session_ctx, received)
            logger.debug(
                "router.observed_persisted",
                session_id=session_id,
                workspace_id=workspace_id or "",
                **_inbound_log_fields(inbound),
            )
        finally:
            current_session.reset(token)

    async def _handle_message_sent(self, event: MessageSent, ctx: EventContext) -> None:
        """Store the message the channel acknowledged in the destination group."""
        payload = event.payload
        address = payload.delivered_address
        outbound = payload.outbound
        memory = self.memory
        if (
            memory is None
            or address is None
            or address.target_type != "group"
            or not payload.delivered_message_id
            or not isinstance(outbound, OutboundMessage)
            or (not outbound.text and not outbound.attachments)
        ):
            return
        session_id = self.get_active_session_id(address)
        if payload.delivery_kind == "reply" and session_id == payload.session_id:
            self._handled_messages(session_id).mark(payload.message.message_id)
        await memory.ensure_session(
            session_id, workspace_id=self._resolve_workspace_id()
        )
        await memory.append_turn(
            session_id,
            acknowledged_group_turn(
                address, payload.delivered_message_id, outbound, event.occurred_at
            ),
        )
        if self._runner:
            self._runner.run_tracker.changed(session_id)

    async def _handle_agent_response_requested(
        self, event: AgentResponseRequested, ctx: EventContext
    ) -> None:
        """Run the main agent when a plugin asks to join a group topic."""
        inbound: InboundMessage = event.payload.message
        address = event.payload.chat_address
        if address.target_type != "group" or _address_from_inbound(inbound) != address:
            logger.warning(
                "router.agent_response_request_rejected",
                reason="group_address_mismatch",
                source=event.source,
                chat_address=str(address),
                payload_session_id=event.payload.session_id,
                requester_plugin_id=event.payload.requester_plugin_id,
            )
            return

        runner = self._runner
        session_id = self.get_active_session_id(address)
        if await self._check_chat_mute(inbound, session_id):
            # The channel has already persisted the observed anchor message.
            # Report rejection so the joiner does not count this as a reply.
            raise RuntimeError(f"muted:{session_id}")
        if runner is not None and not self._can_join(session_id):
            logger.debug(
                "router.agent_response_request_skipped",
                reason="active_run",
                source=event.source,
                session_id=session_id,
                requester_plugin_id=event.payload.requester_plugin_id,
                **_inbound_log_fields(inbound),
            )
            raise RuntimeError(f"active_run:{session_id}")

        workspace_id = self._resolve_workspace_id()
        logger.debug(
            "router.agent_response_requested",
            source=event.source,
            payload_session_id=event.payload.session_id,
            active_session_id=session_id,
            chat_address=str(address),
            requester_plugin_id=event.payload.requester_plugin_id,
            reason_chars=len(event.payload.reason),
            instruction_chars=len(event.payload.instruction),
            **_inbound_log_fields(inbound),
        )
        session_ctx = await self._build_session_context(
            inbound, address, session_id, workspace_id
        )
        token = current_session.set(session_ctx)
        attention_frame = event.payload.attention_frame or AttentionFrame(
            trigger_kind=event.payload.reason,
            anchor_message_id=inbound.message_id,
            messages=tuple(
                message
                for message in event.payload.observed_messages
                if isinstance(message, InboundMessage)
            ),
        )
        attention_frame = replace(
            attention_frame,
            reply_to_message_id=event.payload.reply_to_message_id,
        )
        try:
            await self._dispatch_message(
                inbound,
                session_id,
                workspace_id,
                source_tag="proactive_join",
                agent_instruction=event.payload.instruction,
                reply_to_override=event.payload.reply_to_message_id,
                group_attention=attention_frame,
                attention_episode_id=attention_frame.episode_id,
            )
        finally:
            current_session.reset(token)

    async def _handle_agent_stop_requested(
        self, event: AgentStopRequested, ctx: EventContext
    ) -> None:
        """Gracefully stop the active run for a session (``/stop``, ``/new``).

        This is the single funnel for stop requests: any component may publish
        ``AgentStopRequested`` instead of reaching into the router's run tracker.
        ``request_stop`` only sets the event; the agent loop observes it at the
        next provider-call checkpoint (which is now interruptible) and emits a
        cancelled ``done`` event, so the partial turn is still persisted (#28).
        """
        runner = self._runner
        if runner is None:
            logger.debug(
                "router.agent_stop_skipped",
                reason="no_runner",
                session_id=event.payload.session_id,
                source=event.source,
            )
            return
        runner.run_tracker.request_stop(event.payload.session_id)

    async def execute_mute_command(
        self,
        action: Literal["mute", "unmute"],
        args: str,
        inbound: InboundMessage,
        session_id: str,
    ) -> str:
        """Apply a command to the current chat and stop its in-flight run."""
        if self._mute_service is None:
            return "Error: Chat mute service is unavailable."
        context = current_session.get()
        result = await self._mute_service.command(
            action,
            args,
            _address_from_inbound(inbound),
            context.actor_account_key if context is not None else "",
        )
        if result.stop_agent and self._runner is not None:
            self._runner.run_tracker.request_stop(session_id, invalidate=True)
        return result.text

    async def _check_chat_mute(self, inbound: InboundMessage, session_id: str) -> bool:
        if self._mute_service is None:
            return False
        status = await self._mute_service.status(_address_from_inbound(inbound))
        if status.expired:
            await self._send_outbound(
                inbound,
                session_id,
                OutboundMessage(
                    text=format_system_text(
                        "Chat", "Unmuted", body=self._mute_service.config.notice.online
                    )
                ),
            )
        return status.muted

    async def steer_message(
        self, prompt: str, inbound: InboundMessage, session_id: str
    ) -> str:
        """Queue a prompt first, then gracefully stop this session's active run."""
        prompt = prompt.strip()
        if not prompt:
            return "Usage: /steer <prompt>"
        runner = self._runner
        if runner is None or not runner.has_agent or not self._config.agent_enabled:
            return "Agent is not available."
        if await self._check_chat_mute(inbound, session_id):
            return "Chat is muted. Use /unmute before steering the agent."
        if self._stopping:
            return "Agent is shutting down. Please try again later."

        edit = self.control_group_work(session_id, inbound, "steer", prompt)
        if edit is not None:
            return edit
        if (
            inbound.is_group
            and prompt.startswith("#")
            and self._config.group_time_slicing
        ):
            return "No matching active work for your account."

        self._expire_pending(session_id)
        queue = self._pending.setdefault(session_id, deque())
        if len(queue) >= self._config.pending_messages.max_messages:
            return "The pending message queue is full. Please try again later."
        queue.appendleft(
            PendingMessage(
                inbound=replace(inbound, text=prompt),
                workspace_id=self._resolve_workspace_id(),
                source_tag="steer" if inbound.is_group else "user_input",
                session_context=current_session.get(),
                parse_commands=False,
                batchable=False,
            )
        )
        # Admission and the stop signal must not yield: stopping before queuing
        # could let the old run finish and dispatch an ordinary pending input.
        stopping = runner.run_tracker.request_stop(session_id)
        logger.info("router.message_steered", session_id=session_id, stopping=stopping)
        if stopping:
            return "Steering prompt queued. Stopping the current agent run."
        await self._drain_pending(session_id)
        return "Prompt submitted."

    def control_group_work(
        self,
        session_id: str,
        inbound: InboundMessage,
        action: Literal["list", "stop", "steer"],
        args: str = "",
    ) -> str | None:
        """Control only the authenticated caller's work. None selects legacy routing."""
        if not inbound.is_group or self._runner is None:
            return None
        runs = self._runner.run_tracker.runs_for(session_id)
        items = [run.work for run in runs if run.work and not run.task.done()]
        if not items:
            return None
        context = current_session.get()
        owner = (
            context.actor_account_key
            if context and context.session_id == session_id
            else ""
        )
        owned = [item for item in items if owner and item.owner == owner]
        if action == "list":
            return (
                "\n".join(
                    f"#{w.key} · {w.phase.value} · {w.decisions} decisions"
                    for w in owned
                )
                or "No active work for your account."
            )
        text = args.strip()
        target = ""
        if action == "stop":
            target = text.removeprefix("#")
        elif text.startswith("#"):
            target, _, text = text[1:].partition(" ")
            if not target or not text.strip():
                return "Usage: /steer #id <prompt>"
        if target:
            owned = [w for w in owned if w.key == target]
        elif inbound.reply_to:
            owned = [w for w in owned if inbound.reply_to in w.message_ids]
        if not owned:
            return "No matching active work for your account."
        if len(owned) != 1:
            return "Multiple active requests. Use /tasks and specify #id."
        work = owned[0]
        if action == "stop":
            if work.phase in {Phase.DELIVERING, Phase.FINISHED}:
                return "The reply is already being delivered."
            work.stop.set()
            return f"Stop requested for #{work.key}."
        if not work.amend(text.strip()):
            return f"Cannot accept another correction for #{work.key}."
        return f"Correction queued for #{work.key} at the next decision."

    async def _dispatch_message(
        self,
        inbound: InboundMessage,
        session_id: str,
        workspace_id: str | None,
        *,
        source_tag: str = "user_input",
        agent_instruction: str = "",
        reply_to_override: str | None = None,
        group_attention: AttentionFrame | None = None,
        attention_episode_id: str = "",
        parse_commands: bool = True,
        pending_batch: tuple[PendingMessage, ...] = (),
        received_tick: float | None = None,
    ) -> None:
        """Command matching + agent execution (called within session context)."""
        if pending_batch:
            # The batch already carries the original receipt time. Do not pass
            # two independent copies through the deferred-dispatch contract.
            received_tick = batch_anchor(pending_batch).received_tick
        logger.debug(
            "router.dispatch_start",
            session_id=session_id,
            workspace_id=workspace_id or "",
            **_inbound_log_fields(inbound),
        )
        if _retired(session_id):
            return
        muted = await self._check_chat_mute(inbound, session_id)
        if _retired(session_id):
            return
        # Step 1: Command matching. Proactive joins are not user command invocations.
        match = self._matcher.match(inbound.text, prefix=inbound.command_prefix)
        if parse_commands and source_tag == "user_input" and match.matched:
            entry = self._commands.get(match.name)
            if entry is not None:
                logger.debug(
                    "router.command_matched",
                    command=match.name,
                    session_id=session_id,
                    platform=inbound.platform,
                    chat_id=inbound.chat_id,
                    args_preview=match.args[:80],
                )
                result = await self._execute_command(
                    entry=entry,
                    args=match.args,
                    inbound=inbound,
                    session_id=session_id,
                )
                outbound = self._coerce_command_result(
                    result,
                    default_reply_to=self._default_reply_to(inbound),
                )
                if outbound is not None:
                    if outbound.text.strip():
                        outbound = replace(
                            outbound,
                            text=format_system_text(
                                "Command", f"/{entry.name}", body=outbound.text
                            ),
                        )
                    address = _address_from_inbound(inbound)
                    active_after_command = self.get_active_session_id(
                        address,
                    )
                    logger.debug(
                        "router.command_completed",
                        command=match.name,
                        original_session_id=session_id,
                        active_session_id=active_after_command,
                        active_session_changed=active_after_command != session_id,
                    )
                    await self._send_outbound(inbound, session_id, outbound)
                return
            logger.debug(
                "router.command_missing",
                command=match.name,
                session_id=session_id,
                command_prefix=inbound.command_prefix,
                args_chars=len(match.args),
            )
            # Try matching a workspace skill for unrecognized /commands
            skill_content = (
                None if muted else self._try_match_skill(match.name, workspace_id)
            )
            if skill_content is not None:
                enriched_text = (
                    f"[Skill: {match.name}]\n{skill_content}\n\n"
                    f"---\nUser: {inbound.text}"
                )
                inbound = replace(inbound, text=enriched_text)
                logger.debug(
                    "router.skill_matched",
                    skill_name=match.name,
                    session_id=session_id,
                )
        if muted:
            if self._runner is not None and source_tag != "proactive_join":
                for message in tuple(p.inbound for p in pending_batch) or (inbound,):
                    await self._runner.persist_observed_message(
                        inbound=message,
                        session_id=session_id,
                        workspace_id=workspace_id,
                    )
            logger.debug("router.chat_muted", session_id=session_id)
            return
        if self._stopping:
            logger.debug(
                "router.dispatch_skipped",
                reason="stopping",
                session_id=session_id,
                **_inbound_log_fields(inbound),
            )
            return
        runner = self._runner
        if runner is None or not runner.has_agent:
            logger.debug(
                "router.dispatch_skipped",
                reason="no_agent",
                session_id=session_id,
                has_runner=runner is not None,
                **_inbound_log_fields(inbound),
            )
            return
        if not self._config.agent_enabled:
            logger.debug(
                "router.dispatch_skipped",
                reason="agent_disabled",
                session_id=session_id,
                **_inbound_log_fields(inbound),
            )
            return

        tracker = runner.run_tracker
        ctx = current_session.get()
        owner = ctx.actor_account_key if ctx and ctx.session_id == session_id else ""
        sliced = (
            self._config.group_time_slicing
            and inbound.is_group
            and source_tag in {"user_input", "proactive_join", "steer"}
            and getattr(runner, "supports_slices", False) is True
        )
        if sliced and self._pending.get(session_id):
            await self._notify_expired(session_id)
            if (
                self._stopping
                or self.get_active_session_id(_address_from_inbound(inbound))
                != session_id
            ):
                return
        if source_tag == "proactive_join":
            # The gate may have waited for a model, identity or mute lookup.
            # Never turn a stale opportunity into a queued user request.
            if (
                not self._can_join(session_id)
                or self.get_active_session_id(_address_from_inbound(inbound))
                != session_id
                or (
                    tracker.is_active(session_id)
                    and (not sliced or not self._can_admit_group(session_id, owner))
                )
                or inbound.message_id in self._handled_messages(session_id).ids()
            ):
                raise RuntimeError(f"stale_join:{session_id}")
        if _retired(session_id):
            return
        if tracker.is_active(session_id) and (
            not sliced or not self._can_admit_group(session_id, owner)
        ):
            if not sliced:
                self._expire_pending(session_id)
            queue = self._pending.setdefault(session_id, deque())
            if pending_batch:
                # Another run won the slot during routing/mute checks. These
                # inputs were accepted earlier; retain their age and FIFO order.
                restore_pending_batch(queue, pending_batch)
                return
            if len(queue) >= self._config.pending_messages.max_messages:
                logger.warning("router.message_queue_full", session_id=session_id)
                if source_tag == "user_input":
                    await self._send_outbound(
                        inbound,
                        session_id,
                        OutboundMessage(
                            text="The pending message queue is full. Please try again later.",
                            reply_to=self._default_reply_to(inbound),
                        ),
                    )
                return
            queue.append(
                PendingMessage(
                    inbound=inbound,
                    workspace_id=workspace_id,
                    source_tag=source_tag,
                    agent_instruction=agent_instruction,
                    reply_to_override=reply_to_override,
                    group_attention=group_attention,
                    attention_episode_id=attention_episode_id,
                    session_context=current_session.get(),
                    parse_commands=parse_commands,
                    batchable=parse_commands and not match.matched,
                    received_tick=received_tick,
                )
            )
            logger.debug(
                "router.message_queued",
                session_id=session_id,
                queue_depth=len(self._pending.get(session_id, [])),
                **_inbound_log_fields(inbound),
            )
            return

        stop_event = asyncio.Event()
        work = None
        if sliced:
            work = tracker.new_work(
                session_id,
                stop_event,
                owner,
                tuple(p.inbound.message_id for p in pending_batch)
                or (inbound.message_id,),
                proactive=source_tag == "proactive_join",
            )
            # Freeze this at admission: the original tool can finish during
            # prompt preparation. Its follow-up must never launch a second job.
            work.attention_only = work.proactive and tracker.is_active(session_id)
            if ctx and owner and source_tag in {"user_input", "proactive_join"}:
                attention = work.lane.attention
                attention.handled = self._handled_messages(session_id)
                attention.start(work, ctx)
                if group_attention:
                    work.focus_ids = frozenset(
                        [
                            inbound.message_id,
                            *(m.message_id for m in group_attention.messages),
                        ]
                    )
                elif source_tag == "user_input" and not match.matched:
                    for message in tuple(p.inbound for p in pending_batch) or (
                        inbound,
                    ):
                        attention.observe(message, ctx, work.changed_at, direct=True)
        task = asyncio.create_task(
            self._run_agent_in_background(
                _AgentDispatchRequest(
                    runner=runner,
                    inbound=inbound,
                    session_id=session_id,
                    workspace_id=workspace_id,
                    stop_event=stop_event,
                    work=work,
                    source_tag=source_tag,
                    agent_instruction=agent_instruction,
                    reply_to_override=reply_to_override,
                    group_attention=group_attention,
                    attention_episode_id=attention_episode_id,
                    received_tick=received_tick,
                    inbound_batch=(
                        tuple(p.inbound for p in pending_batch)
                        if len(pending_batch) > 1
                        else ()
                    ),
                )
            )
        )
        tracker.start(session_id, task, stop_event, work=work)
        # A task cancelled before entering its coroutine cannot run finally.
        task.add_done_callback(lambda _: tracker.finish(session_id, stop_event))
        if len(pending_batch) > 1:
            logger.debug(
                "router.pending_batch_dispatched",
                session_id=session_id,
                batch_size=len(pending_batch),
                message_ids=[p.inbound.message_id for p in pending_batch],
            )
        logger.debug(
            "router.agent_dispatched",
            session_id=session_id,
            work_id=work.key if work else "",
            workspace_id=workspace_id or "",
            **_inbound_log_fields(inbound),
        )

    async def _run_agent_in_background(
        self,
        request: _AgentDispatchRequest,
    ) -> None:
        """Run agent loop in background, streaming responses as they arrive."""
        state = _AgentDeliveryState()
        reasoning_display = await self._load_reasoning_display_config(
            request.session_id
        )
        logger.debug(
            "router.agent_run_start",
            session_id=request.session_id,
            workspace_id=request.workspace_id or "",
            reasoning_display=reasoning_display.show,
            reasoning_max_chars=reasoning_display.max_chars,
            **_inbound_log_fields(request.inbound),
        )
        self._publish_agent_run_started(request)
        try:
            if await self._check_chat_mute(request.inbound, request.session_id):
                if request.source_tag != "proactive_join":
                    for message in request.inbound_batch or (request.inbound,):
                        await request.runner.persist_observed_message(
                            inbound=message,
                            session_id=request.session_id,
                            workspace_id=request.workspace_id,
                        )
                state.cancelled = True
                return
            stream = request.runner.run_stream(
                user_message=request.inbound.text,
                session_id=request.session_id,
                system_prompt=self._config.system_prompt,
                workspace_id=request.workspace_id,
                attachments=request.inbound.attachments,
                message_context=context_from_inbound(request.inbound),
                source_tag=request.source_tag,
                agent_instruction=request.agent_instruction,
                trigger_kind=_trigger_kind(
                    request.inbound,
                    source_tag=request.source_tag,
                ),
                group_input=self._group_run_input(request),
                attention_episode_id=request.attention_episode_id,
                stop_event=request.stop_event,
                inbound_batch=request.inbound_batch,
                work=request.work,
            )
            # Close on the same task if a delivery fails while the generator
            # is suspended. The session lease must drain before tracker.finish.
            async with aclosing(stream):
                async for event in stream:
                    self._log_agent_event(request.session_id, event)
                    await self._handle_agent_event(
                        request,
                        event,
                        reasoning_display,
                        state,
                    )
        except _RetiredReply:
            state.cancelled = True
        except _ReplyDeliveryFailed:
            state.crashed = True
            state.done_error = "delivery_unconfirmed"
            logger.warning(
                "router.reply_delivery_unconfirmed", session_id=request.session_id
            )
        except asyncio.CancelledError:
            state.cancelled = True
            logger.debug("router.agent_cancelled", session_id=request.session_id)
            raise
        except Exception as exc:
            state.crashed = True
            state.done_error = type(exc).__name__
            logger.exception(
                "router.agent_run_failed",
                session_id=request.session_id,
            )
            try:
                if _retired(request.session_id) or (
                    request.work and (request.work.held or request.work.silent_stop)
                ):
                    return
                if not await self._should_notify_error(request):
                    return
                await self._send_response(
                    request.inbound,
                    request.session_id,
                    format_system_text(
                        "Agent",
                        "Failed",
                        body="An error occurred during agent execution.",
                    ),
                    reply_to_override=request.reply_to_override,
                    request=request,
                )
            except Exception:
                logger.debug(
                    "router.error_send_failed",
                    session_id=request.session_id,
                )
        finally:
            await self._finish_agent_run(request, state)

    def _group_run_input(self, request: _AgentDispatchRequest) -> GroupRunInput | None:
        address = _address_from_inbound(request.inbound)
        if address.target_type != "group" or request.source_tag not in {
            "user_input",
            "proactive_join",
            "steer",
        }:
            return None
        return GroupRunInput(
            request.inbound_batch or (request.inbound,),
            request.group_attention,
        )

    def _publish_agent_run_started(self, request: _AgentDispatchRequest) -> None:
        """Publish the non-blocking start lifecycle event."""
        self._event_bus.publish_nowait(
            AgentRunStarted(
                payload=AgentRunPayload(
                    session_id=request.session_id,
                    workspace_id=request.workspace_id or "",
                ),
                source="message_router",
            )
        )

    @staticmethod
    def _log_agent_event(session_id: str, event: LoopEvent) -> None:
        logger.debug(
            "router.agent_event",
            session_id=session_id,
            event_type=event.type,
            trace_id=event.trace_id or "",
            text_chars=len(event.text or ""),
            reasoning_chars=len(event.reasoning or ""),
            final_response_chars=len(event.final_response or ""),
            tool_names=list(event.tool_names or []),
            error=event.error or "",
        )

    async def _handle_agent_event(
        self,
        request: _AgentDispatchRequest,
        event: LoopEvent,
        reasoning_display: ReasoningDisplayConfig,
        state: _AgentDeliveryState,
    ) -> None:
        """Route one loop event to its delivery behavior."""
        if _retired(request.session_id) or (
            request.work and (request.work.invalidated or request.work.silent_stop)
        ):
            state.cancelled = True
            return
        if request.work and request.work.held:
            if event.type == "done":
                state.done_error = event.error or ""
                state.terminal_state = event.terminal_state or ""
            return
        if request.work and request.stop_event.is_set() and event.type != "done":
            return
        if event.type == "text":
            await self._handle_agent_text(
                request,
                event,
                reasoning_display,
                state,
            )
        elif event.type == "done":
            await self._handle_agent_done(
                request,
                event,
                reasoning_display,
                state,
            )

    async def _handle_agent_text(
        self,
        request: _AgentDispatchRequest,
        event: LoopEvent,
        reasoning_display: ReasoningDisplayConfig,
        state: _AgentDeliveryState,
    ) -> None:
        reasoning = self._prepare_reasoning(event.reasoning, reasoning_display)
        send_text = self._normalize_agent_text(event.text)
        if send_text is None:
            return
        if send_text and send_text != state.last_sent:
            ack = await self._send_response(
                request.inbound,
                request.session_id,
                send_text,
                reasoning=reasoning,
                reply_to_override=request.reply_to_override,
                request=request,
            )
            state.record_reply(request, ack)
            state.last_sent = send_text
        elif reasoning and not send_text:
            await self._send_response(
                request.inbound,
                request.session_id,
                "",
                reasoning=reasoning,
                reply_to_override=request.reply_to_override,
                request=request,
            )

    async def _handle_agent_done(
        self,
        request: _AgentDispatchRequest,
        event: LoopEvent,
        reasoning_display: ReasoningDisplayConfig,
        state: _AgentDeliveryState,
    ) -> None:
        state.done_error = event.error or ""
        state.terminal_state = event.terminal_state or ""
        if is_failed_response(state.terminal_state, event.error):
            state.cancelled = (
                event.error == "cancelled" or event.terminal_state == "cancelled"
            )
            if not await self._should_notify_error(request):
                return
        if state.cancelled:
            state.cancelled = True
            await self._send_response(
                request.inbound,
                request.session_id,
                (
                    format_system_text(
                        "Agent",
                        "Interrupted",
                        body="Service is shutting down; the current response was interrupted.",
                    )
                    if self._stopping
                    else format_system_text("Agent", "Stopped")
                ),
                reply_to_override=request.reply_to_override,
                request=request,
                stop_notice=True,
            )
            return

        state.done_error = event.error or ""
        final = self._normalize_agent_text(event.final_response or "")
        if final is None or not final or final == state.last_sent:
            return
        reasoning = self._prepare_reasoning(event.reasoning, reasoning_display)
        ack = await self._send_response(
            request.inbound,
            request.session_id,
            final,
            reasoning=reasoning,
            reply_to_override=request.reply_to_override,
            request=request,
        )
        if not is_failed_response(state.terminal_state, event.error):
            state.record_reply(request, ack)

    async def _should_notify_error(self, request: _AgentDispatchRequest) -> bool:
        return await should_notify_error(
            self.memory,
            request.session_id,
            trigger_kind=_trigger_kind(request.inbound, source_tag=request.source_tag),
        )

    def _normalize_agent_text(self, text: str | None) -> str | None:
        """Apply silent-reply suppression and remove the context envelope."""
        result = normalize_reply_text(
            text, enable_silent_reply=self._config.enable_silent_reply
        )
        return None if result.action and not result.text else result.text

    async def _finish_agent_run(
        self,
        request: _AgentDispatchRequest,
        state: _AgentDeliveryState,
    ) -> None:
        """Publish one terminal event, release tracking, and drain the queue."""
        request.runner.run_tracker.finish(request.session_id, request.stop_event)
        terminal = self._terminal_status(state)
        event_type = AgentRunCancelled if state.cancelled else AgentRunFinished
        self._event_bus.publish_nowait(
            event_type(
                payload=AgentRunPayload(
                    session_id=request.session_id,
                    workspace_id=request.workspace_id or "",
                    terminal=terminal,
                    error=state.done_error,
                ),
                source="message_router",
            )
        )
        logger.debug("router.agent_run_finished", session_id=request.session_id)
        if self._stopping:
            self._pending.pop(request.session_id, None)
        else:
            await self._drain_pending(request.session_id)

    @staticmethod
    def _terminal_status(state: _AgentDeliveryState) -> str:
        if state.cancelled:
            return "cancelled"
        if state.crashed:
            return "crashed"
        if state.done_error:
            return "failed"
        if state.terminal_state in {"failed", "incomplete"}:
            return state.terminal_state
        return "completed"

    def _can_admit_group(self, session_id: str, owner: str) -> bool:
        assert self._runner is not None
        runs = self._runner.run_tracker.runs_for(session_id)
        capacity = self._config.group_max_active_runs
        # One prolific requester cannot fill all four default slots. Two
        # independent turns by the same actor can still run side by side.
        return (
            len(runs) < capacity
            and all(run.work for run in runs)
            and sum(1 for run in runs if run.work and run.work.owner == owner)
            < max(2, capacity - 1)
        )

    async def _notify_expired(self, session_id: str) -> None:
        for pending in self._expire_pending(session_id):
            if not (
                self._config.group_time_slicing
                and pending.inbound.is_group
                and pending.source_tag == "user_input"
                and not self._stopping
                and self.get_active_session_id(_address_from_inbound(pending.inbound))
                == session_id
            ):
                continue
            token = current_session.set(pending.session_context)
            try:
                await self._send_response(
                    pending.inbound,
                    session_id,
                    "这条请求排队太久，已过期，尚未执行。如果仍然需要，请重新发一次。",
                    reply_to_override=pending.reply_to_override,
                )
            except Exception:
                logger.warning(
                    "router.expiry_notice_failed", session_id=session_id, exc_info=True
                )
            finally:
                current_session.reset(token)

    def _expire_pending(self, session_id: str) -> list[PendingMessage]:
        """Discard stale queued inputs before admission or dispatch."""
        queue = self._pending.get(session_id)
        cutoff = time.monotonic() - self._config.pending_messages.ttl_seconds
        if queue is None:
            return []
        # Steering inserts at the front, so queue order is not timestamp order.
        remaining = deque(item for item in queue if item.queued_at > cutoff)
        expired = len(queue) - len(remaining)
        if remaining:
            self._pending[session_id] = remaining
        else:
            self._pending.pop(session_id, None)
        if expired:
            logger.warning(
                "router.pending_messages_expired", session_id=session_id, count=expired
            )
        return [item for item in queue if item.queued_at <= cutoff]

    async def _drain_pending(self, session_id: str) -> None:
        """Dispatch a bounded compatible batch under its original actor context."""
        await self._notify_expired(session_id)
        while queue := self._pending.get(session_id):
            index = 0
            if self._runner and self._runner.run_tracker.is_active(session_id):
                first = self._runner.run_tracker.get(session_id)
                if first and first.work:
                    # Leave ineligible requests in place. Never join messages
                    # across an intervening actor or an independent reply chain.
                    for index, candidate in enumerate(queue):
                        ctx = candidate.session_context
                        if self._can_admit_group(
                            session_id, ctx.actor_account_key if ctx else ""
                        ):
                            break
                    else:
                        return
            if index:
                batch = (queue[index],)
                del queue[index]
            else:
                batch = take_pending_batch(
                    queue, self._config.pending_messages, self._matcher
                )
            pending = batch_anchor(batch)
            if not queue:
                del self._pending[session_id]
            token = current_session.set(pending.session_context)
            try:
                await self._dispatch_message(
                    pending.inbound,
                    session_id,
                    pending.workspace_id,
                    source_tag=pending.source_tag,
                    agent_instruction=pending.agent_instruction,
                    reply_to_override=pending.reply_to_override,
                    group_attention=pending.group_attention,
                    attention_episode_id=pending.attention_episode_id,
                    parse_commands=pending.parse_commands,
                    pending_batch=batch,
                )
            finally:
                current_session.reset(token)
            if self._runner is not None and self._runner.run_tracker.is_active(
                session_id
            ):
                return

    async def _load_reasoning_display_config(
        self, session_id: str
    ) -> ReasoningDisplayConfig:
        """Resolve reasoning display config from session runtime metadata."""
        show = self._config.show_reasoning
        memory = self.memory
        if memory is not None:
            try:
                meta = await memory.get_session_meta(session_id)
                runtime = runtime_settings_from_meta(meta)
                if runtime.reasoning.show is not None:
                    show = runtime.reasoning.show
            except Exception:
                logger.warning(
                    "router.runtime_settings_load_failed",
                    session_id=session_id,
                    exc_info=True,
                )
        return ReasoningDisplayConfig(
            show=show,
            max_chars=self._config.reasoning_max_chars,
        )

    def _prepare_reasoning(
        self,
        reasoning: str | None,
        display: ReasoningDisplayConfig,
    ) -> str:
        """Truncate reasoning if display is enabled."""
        if not display.show or not reasoning:
            return ""
        limit = display.max_chars
        if limit and len(reasoning) > limit:
            return reasoning[:limit] + "..."
        return reasoning

    async def _send_response(
        self,
        inbound: InboundMessage,
        session_id: str,
        text: str,
        *,
        reasoning: str = "",
        reply_to_override: str | None = None,
        request: _AgentDispatchRequest | None = None,
        stop_notice: bool = False,
    ) -> str | None:
        """Send response through the originating channel."""
        if await self._check_chat_mute(inbound, session_id):
            return
        if not text and not reasoning:
            logger.debug(
                "router.response_skipped",
                reason="empty_response",
                session_id=session_id,
                **_inbound_log_fields(inbound),
            )
            return

        reply_to = (
            self._default_reply_to(inbound)
            if reply_to_override is None
            else reply_to_override
        )
        logger.debug(
            "router.response_prepared",
            session_id=session_id,
            response_text_chars=len(text),
            response_reasoning_chars=len(reasoning),
            default_reply_to=reply_to,
            **_inbound_log_fields(inbound),
        )

        def check() -> None:
            work = request.work if request else None
            if request and not stop_notice and request.stop_event.is_set():
                raise _RetiredReply
            if _retired(session_id) or (
                work and (work.invalidated or work.silent_stop or work.held)
            ):
                raise _RetiredReply

        try:
            return await self._send_outbound(
                inbound,
                session_id,
                OutboundMessage(
                    text=text,
                    reply_to=reply_to,
                    reasoning=reasoning,
                ),
                admission_check=check,
            )
        except _RetiredReply:
            raise
        except Exception as exc:
            if request is None:
                raise
            raise _ReplyDeliveryFailed from exc

    def _default_reply_to(self, inbound: InboundMessage) -> str:
        """Return the inbound message id when reply-by-default is enabled."""
        if not inbound.message_id:
            return ""
        if not self._should_reply_to_inbound(inbound.platform):
            return ""
        return inbound.message_id

    def _should_reply_to_inbound(self, platform: str) -> bool:
        """Resolve reply-to behavior from channel override or router default."""
        channel = self._channels.get(platform)
        override = getattr(channel, "reply_to_inbound", None) if channel else None
        if isinstance(override, bool):
            return override
        return self._config.reply_to_inbound

    async def _send_outbound(
        self,
        inbound: InboundMessage,
        session_id: str,
        outbound: OutboundMessage,
        *,
        admission_check: Callable[[], None] | None = None,
    ) -> str | None:
        """Send an outbound message through the originating channel."""
        if not outbound.text and not outbound.attachments:
            logger.debug(
                "message_router.outbound_skipped",
                reason="empty_outbound",
                session_id=session_id,
                **_inbound_log_fields(inbound),
                **_outbound_log_fields(outbound),
            )
            return

        turn_ctx = current_session.get()
        payload = MessagePayload(
            message=inbound,
            session_id=session_id,
            outbound=outbound,
            conversation_id=turn_ctx.effective_conversation_id if turn_ctx else "",
            transport_address=turn_ctx.transport_address if turn_ctx else "",
            reply_route=turn_ctx.reply_route if turn_ctx else "",
            credential_id=turn_ctx.credential_id if turn_ctx else "",
            actor_account_key=turn_ctx.actor_account_key if turn_ctx else "",
        )

        # Node-originated turns are delivered by NodeEventBridge.  Publishing
        # MessageSent here keeps the normal event contract without inventing a
        # fake Channel implementation or treating a device as a chat account.
        reply_route = payload.reply_route
        if reply_route.startswith("node:"):
            # Publish MessageSending event for observation/audit hooks.
            sending_result = await self._event_bus.publish(
                MessageSending(payload=payload, source="message_router")
            )
            logger.debug(
                "message_router.message_sending_published",
                session_id=session_id,
                dispatched=sending_result.dispatched,
                failure_count=len(sending_result.failures),
                **_inbound_log_fields(inbound),
                **_outbound_log_fields(outbound),
            )

            # Run motion planner only on the Desktop node path so
            # non-Desktop channels (milky, telegram, onebot) are never
            # blocked by this LLM call.
            if self._motion_planner is not None and outbound.text.strip():
                try:
                    plan = await self._motion_planner.plan(
                        outbound.text, session_id=session_id
                    )
                    if plan is not None:
                        outbound.extra["display_plan"] = plan.to_display_plan_dict()
                except Exception:
                    logger.warning(
                        "motion_planner.unexpected_error",
                        session_id=session_id,
                        exc_info=True,
                    )
            if admission_check:
                admission_check()
            sent_result = await self._event_bus.publish(
                MessageSent(payload=payload, source="message_router")
            )
            logger.debug(
                "message_router.node_response_dispatched",
                session_id=session_id,
                reply_route=reply_route,
                message_sent_dispatched=sent_result.dispatched,
                message_sent_failure_count=len(sent_result.failures),
            )
            return

        outbound_message = (
            _with_chat_address(outbound, _address_from_inbound(inbound))
            if inbound.platform in {"milky", "onebot", "feishu", "github"}
            else outbound
        )
        msg_id = await send_channel_message(
            self._channels,
            inbound.platform,
            inbound.chat_id,
            outbound_message,
            event_bus=self._event_bus,
            payload=payload,
            source="message_router",
            admission_check=admission_check,
            cleanup=partial(self._cleanup_message_temp_files, session_id=session_id),
        )
        logger.debug(
            "message_router.response_sent",
            platform=inbound.platform,
            chat_id=inbound.chat_id,
            session_id=session_id,
            msg_id=msg_id,
            **_outbound_log_fields(outbound_message),
        )
        return msg_id

    async def _cleanup_message_temp_files(
        self, outbound: OutboundMessage, *, session_id: str
    ) -> None:
        if self._temp_file_service is None or not outbound.attachments:
            return
        try:
            removed = await self._temp_file_service.cleanup_message(outbound)
            if removed:
                logger.debug(
                    "message_router.managed_temp_cleanup",
                    session_id=session_id,
                    removed=removed,
                    attachment_count=len(outbound.attachments),
                )
        except Exception:
            logger.warning(
                "message_router.managed_temp_cleanup_failed",
                session_id=session_id,
                exc_info=True,
            )

    async def _execute_command(
        self,
        *,
        entry: CommandEntry,
        args: str,
        inbound: InboundMessage,
        session_id: str,
    ) -> CommandHandlerResult:
        """Run a command handler with router-level timeout protection."""
        permits = (
            self._commands.permits
            if isinstance(self._commands, CommandRegistry)
            else None
        )

        def binding() -> Boundary:
            ctx = current_session.get()
            return Boundary(
                "command:" + entry.name,
                ctx.actor_account_key if ctx else "",
                session_id,
                digest(inbound.platform, inbound.chat_id, inbound.message_id, args),
                entry.plugin_id,
                self._commands.generation(entry.name),
            )

        store = (
            self._channels.coordination_store
            if isinstance(self._channels, ChannelRegistry)
            else None
        )
        issued = binding() if permits or store else None

        async def invoke() -> CommandHandlerResult:
            if _retired(session_id):
                return None
            if issued is None:
                return await entry.handler(
                    args=args, inbound=inbound, session_id=session_id
                )
            # Stable inbound IDs are fenced by the router. A separate intent
            # records command entry even on transports without such IDs.
            operation = Effect(
                "command",
                fresh_operation(),
                digest(
                    issued.actor,
                    issued.action,
                    issued.target,
                    issued.arguments,
                    issued.source,
                ),
            )
            async with (
                operation.issue(store, "command") if store else nullcontext() as attempt
            ):
                if attempt and attempt.receipt:
                    raise EffectUnconfirmed("Command already dispatched")

                @contextmanager
                def admit() -> Iterator[None]:
                    if _retired(session_id):
                        raise _RetiredReply
                    if (
                        issued is None
                        or self._commands.get(entry.name) is not entry
                        or issued != binding()
                    ):
                        raise PermissionError("Command registration has expired")
                    with (
                        issued.consume(permits, binding()) if permits else nullcontext()
                    ):
                        if attempt:
                            attempt.started = True
                        yield

                result = await dispatch_guarded(
                    entry.handler,
                    admit,
                    args=args,
                    inbound=inbound,
                    session_id=session_id,
                )
                if attempt:
                    attempt.receipt = "handler_returned"
                return result

        try:
            return await asyncio.wait_for(
                invoke(),
                timeout=self._config.command_timeout_seconds,
            )
        except _RetiredReply:
            return None
        except TimeoutError:
            logger.warning(
                "message_router.command_timeout",
                command=entry.name,
                plugin_id=entry.plugin_id,
                timeout=self._config.command_timeout_seconds,
            )
            return self._config.command_timeout_message

    def _coerce_command_result(
        self, result: CommandHandlerResult, *, default_reply_to: str = ""
    ) -> OutboundMessage | None:
        """Normalize supported command return values to OutboundMessage."""
        if result is None:
            return None
        if isinstance(result, str):
            if not result:
                return None
            return OutboundMessage(text=result, reply_to=default_reply_to)
        if isinstance(result, OutboundMessage):
            return result
        if isinstance(result, CommandResult):
            if result.suppress_response:
                return None
            return result.message

        logger.warning(
            "message_router.command_result_unsupported",
            result_type=type(result).__name__,
        )
        return OutboundMessage(text=str(result))

    def _resolve_workspace_id(self) -> str | None:
        """Return active workspace id for context injection."""
        if self._workspace is None:
            return None
        metadata = self._workspace.get_active_workspace()
        return metadata.workspace_id

    def _try_match_skill(self, name: str, workspace_id: str | None) -> str | None:
        """Load full skill content for a slash-command with no built-in handler."""
        if workspace_id is None or self._workspace is None:
            return None
        try:
            return self._workspace.read_skill(workspace_id, name)
        except Exception:
            logger.debug(
                "router.skill_match_failed",
                skill_name=name,
                exc_info=True,
            )
            return None

    @staticmethod
    def make_session_id(address: ChatAddress) -> str:
        """Return a deterministic typed session ID."""
        if not address.is_typed:
            raise ValueError("Cannot create a session ID for an untyped address")
        return address.chat_key

    @staticmethod
    def make_new_session_id(address: ChatAddress) -> str:
        """Generate a new typed session ID for /new."""
        if not address.is_typed:
            raise ValueError("Cannot create a new session for an untyped address")
        suffix = uuid4().hex[:8]
        return f"{address.chat_key}:{suffix}"


def _with_received_at(inbound: InboundMessage, received_at: float) -> InboundMessage:
    if not inbound.is_group:
        return inbound
    context = context_from_inbound(inbound)
    if context.timestamp > 0:
        return inbound
    return replace(
        inbound,
        timestamp=received_at,
        message_context=replace(context, timestamp=received_at),
    )


def _trigger_kind(inbound: InboundMessage, *, source_tag: str) -> str:
    """Classify why one inbound message started an agent run."""
    if source_tag != "user_input":
        return source_tag
    if not inbound.is_group:
        return "private"
    if inbound.mentions_bot:
        return "mention"
    prefix = inbound.command_prefix or "/"
    if prefix and inbound.text.lstrip().startswith(prefix):
        return "command"
    return "always"


def _with_chat_address(
    outbound: OutboundMessage, address: ChatAddress
) -> OutboundMessage:
    if "chat_address" in outbound.extra:
        return outbound
    extra = dict(outbound.extra)
    extra["chat_address"] = str(address)
    return OutboundMessage(
        text=outbound.text,
        reply_to=outbound.reply_to,
        reasoning=outbound.reasoning,
        extra=extra,
        attachments=outbound.attachments,
    )


def _inbound_log_fields(inbound: InboundMessage) -> dict[str, object]:
    return {
        "platform": inbound.platform,
        "chat_id": inbound.chat_id,
        "user_id": inbound.user_id,
        "message_id": inbound.message_id,
        "is_group": inbound.is_group,
        "text_chars": len(inbound.text),
        "text_preview": inbound.text[:120],
        "attachment_count": len(inbound.attachments),
        "attachment_kinds": [att.kind for att in inbound.attachments],
        "mentions_bot": inbound.mentions_bot,
        "mentioned_user_ids": list(inbound.mentioned_user_ids),
        "reply_to": inbound.reply_to,
        "command_prefix": inbound.command_prefix,
    }


def _outbound_log_fields(outbound: OutboundMessage) -> dict[str, object]:
    return {
        "outbound_text_chars": len(outbound.text),
        "outbound_text_preview": outbound.text[:120],
        "outbound_reasoning_chars": len(outbound.reasoning),
        "outbound_attachment_count": len(outbound.attachments),
        "outbound_attachment_types": [att.type for att in outbound.attachments],
        "outbound_reply_to": outbound.reply_to,
        "outbound_extra_keys": sorted(outbound.extra.keys()),
    }
