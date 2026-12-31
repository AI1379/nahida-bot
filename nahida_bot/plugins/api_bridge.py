"""RealBotAPI — bridges the SDK-facing BotAPI protocol to bot internals."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from uuid import uuid4
from datetime import datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Coroutine, TypeGuard, cast

import structlog
from nahida_bot_sdk.commands import CommandArgument, CompletionChoice, CompletionQuery
from nahida_bot_sdk.plugin import bind_decorated_registrations

from nahida_bot.agent.context import MessageRole
from nahida_bot.core.chat_address import ChatAddress, SessionKey
from nahida_bot.core.chat_address import (
    address_from_inbound as _address_from_inbound_message,
)
from nahida_bot.core.exceptions import PermissionDenied
from nahida_bot.core.group_timeline import order_group_history
from nahida_bot.core.task_runtime.postprocess import PostprocessQueue
from nahida_bot.core.outbound import send_channel_message
from nahida_bot.core.performance.events import background_context
from nahida_bot.core.runtime_settings import (
    RUNTIME_META_KEY,
    merge_runtime_meta,
    runtime_meta_from_session_meta,
)
from nahida_bot.plugins.base import (
    AttentionFrame,
    ChannelService,
    InboundAttachment,
    InboundMessage,
    MediaDownloadResult,
    MemoryRef,
    OutboundMessage,
    PluginLogger,
    SubscriptionHandle,
    WebhookHandle,
    WebhookRequest,
    WebhookResponse,
)
from nahida_bot.plugins.commands import (
    CommandEntry,
    CommandHandlerResult,
    CommandInfo,
    run_argument_completion,
)
from nahida_bot.plugins.permissions import PermissionChecker
from nahida_bot.plugins.registry import HandlerEntry, PromptSupplementEntry, ToolEntry
from nahida_bot.plugins.service_api import PluginServiceAPI
from nahida_bot.plugins.services import PluginServiceRegistry
from nahida_bot.plugins.runtime_services import (
    RUNTIME_SERVICE_UNSET,
    RuntimeServiceUnset,
)

if TYPE_CHECKING:
    from nahida_bot.agent.context import ContextMessage
    from nahida_bot.agent.media.store import MediaStore
    from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
    from nahida_bot.agent.providers.base import ChatProvider, ProviderResponse
    from nahida_bot.core.events import EventBus
    from nahida_bot.core.temp_files import ManagedTempFileService
    from nahida_bot.db.repositories.sqlite_message_delivery_repo import (
        SQLiteMessageDeliveryStore,
    )
    from nahida_bot.db.repositories.sqlite_plugin_data_repo import (
        SQLitePluginDataRepository,
    )
    from nahida_bot.db.repositories.sqlite_plugin_secret_repo import (
        SQLitePluginSecretRepository,
    )
    from nahida_bot.plugins.manifest import PluginManifest
    from nahida_bot.workspace.manager import WorkspaceManager


_PROVIDER_ALLOWED_PHASES = frozenset({"pre-agent"})


@dataclass(slots=True)
class _EventRegistration:
    event_type: type
    handler: Callable[..., Awaitable[None]]
    adapted_handler: Callable[..., Awaitable[None]] | None = None
    subscription: Any | None = None
    active: bool = False
    registration_id: str = field(default_factory=lambda: uuid4().hex)


@dataclass(slots=True)
class _WebhookRegistration:
    path: str
    handler: Callable[[WebhookRequest], Awaitable[WebhookResponse | None]]
    methods: tuple[str, ...]
    service_handle: Any | None = None
    active: bool = False


class _StoredSubscriptionHandle:
    """Stable handle for an event registration remembered by RealBotAPI."""

    def __init__(self, api: "RealBotAPI", registration: _EventRegistration) -> None:
        self._api = api
        self._registration = registration
        self._unsubscribed = False

    def unsubscribe(self) -> None:
        if self._unsubscribed:
            return
        self._api._remove_event_registration(self._registration)
        self._unsubscribed = True


class _StoredWebhookHandle:
    """Stable handle for a webhook endpoint remembered by RealBotAPI."""

    def __init__(self, api: "RealBotAPI", registration: _WebhookRegistration) -> None:
        self._api = api
        self._registration = registration
        self._unsubscribed = False

    def unsubscribe(self) -> None:
        if self._unsubscribed:
            return
        self._api._remove_webhook_registration(self._registration)
        self._unsubscribed = True


class _PluginLogger:
    """Structured logger scoped to a single plugin."""

    def __init__(self, plugin_id: str) -> None:
        self._logger = structlog.get_logger(f"plugin.{plugin_id}")
        self._plugin_id = plugin_id

    def debug(self, msg: str, **kwargs: object) -> None:
        self._logger.debug(msg, plugin_id=self._plugin_id, **kwargs)

    def info(self, msg: str, **kwargs: object) -> None:
        self._logger.info(msg, plugin_id=self._plugin_id, **kwargs)

    def warning(self, msg: str, **kwargs: object) -> None:
        self._logger.warning(msg, plugin_id=self._plugin_id, **kwargs)

    def error(self, msg: str, **kwargs: object) -> None:
        self._logger.error(msg, plugin_id=self._plugin_id, **kwargs)

    def exception(self, msg: str, **kwargs: object) -> None:
        self._logger.exception(msg, plugin_id=self._plugin_id, **kwargs)


class RealBotAPI(PluginServiceAPI):
    """Concrete BotAPI implementation injected into each plugin instance.

    Every method first runs through PermissionChecker, then delegates
    to the real bot subsystem (EventBus, WorkspaceManager, SQLiteMemoryStore).
    """

    def __init__(
        self,
        plugin_id: str,
        manifest: PluginManifest,
        event_bus: EventBus,
        workspace_manager: WorkspaceManager | None,
        memory_store: SQLiteMemoryStore | None,
        permission_checker: PermissionChecker,
        tool_registry: Any,  # ToolRegistry — use Any to avoid circular import
        handler_registry: Any,  # HandlerRegistry
        command_registry: Any,  # CommandRegistry
        channel_registry: Any | None = None,  # ChannelRegistry
        provider_manager: Any | None = None,  # ProviderManager
        model_router: Any | None = None,  # ModelRouter
        scheduler_service: Any | None = None,  # SchedulerService
        orchestration_service: Any | None = None,  # AgentOrchestrator
        message_delivery_store: SQLiteMessageDeliveryStore | None = None,
        plugin_data_repo: SQLitePluginDataRepository | None = None,
        plugin_secret_repo: SQLitePluginSecretRepository | None = None,
        supplement_registry: Any | None = None,  # PromptSupplementRegistry
        status_provider_registry: Any | None = None,  # StatusProviderRegistry
        webhost_service: Any | None = None,  # WebHostService
        task_manager: Any | None = None,  # TaskManager
        document_store_manager: Any | None = None,  # DocumentStoreManager
        temp_file_service: ManagedTempFileService | None = None,
        memory_soft_scope: bool = False,
        memory_cross_chat_enabled: bool = True,
        memory_cross_chat_weights: dict[str, float] | None = None,
        speech_service: Any | None = None,  # SpeechService (shared)
        desktop_surface_registry: Any | None = None,
        exec_runner: Any | None = None,
        service_registry: PluginServiceRegistry | None = None,
    ) -> None:
        self._service_registry = service_registry
        self._registered_services = {}
        self._plugin_id = plugin_id
        self._manifest = manifest
        self._event_bus = event_bus
        self._workspace = workspace_manager
        self._memory = memory_store
        # Whether soft-scope cross-scope public recall is on (Piece A2). Mirrors
        # the SessionRunner flag so plugin memory_search / /memory search stay
        # consistent with auto-injection. Default off = no behavior change.
        self._memory_soft_scope = memory_soft_scope
        # Intent-triggered cross-chat recall (A1): the recall_cross_chat tool
        # fuses public+portable memory items with raw turns via weighted RRF.
        # Mirrors ``memory.retrieval.cross_chat_*`` config; weights keyed by
        # retrieval source type.
        self._memory_cross_chat_enabled = memory_cross_chat_enabled
        self._memory_cross_chat_weights = dict(memory_cross_chat_weights or {})
        # Lazily-built unified MemoryService over ``_memory``. All consumer
        # memory reads/writes (memory_search / memory_store / search_chat_history
        # / the /memory command) delegate here so the agent SDK and the gateway
        # REST API share one read-cascade + write + projection implementation.
        self._memory_service_cache: Any = None
        self._message_delivery_store = message_delivery_store
        self._plugin_data_repo = plugin_data_repo
        self._plugin_secret_repo = plugin_secret_repo
        self._permissions = permission_checker
        self._tool_registry = tool_registry
        self._handler_registry = handler_registry
        self._command_registry = command_registry
        self._channel_registry = channel_registry
        self._provider_manager = provider_manager
        self._model_router = model_router
        self._scheduler_service = scheduler_service
        self.exec_runner = exec_runner
        self._orchestration_service = orchestration_service
        self._chat_metadata_store: Any | None = None
        self._logger = _PluginLogger(plugin_id)
        self._speech_service = speech_service
        self._registrations_active = False
        self._generation = 0
        self._background: set[asyncio.Task[Any]] = set()
        self._decorated_registrations_added = False
        self._registered_commands: dict[str, CommandEntry] = {}
        self._registered_command_names: dict[str, str] = {}
        self._active_commands: set[str] = set()
        self._registered_tools: dict[str, ToolEntry] = {}
        self._active_tools: set[str] = set()
        self._event_registrations: list[_EventRegistration] = []
        self._registered_channels: dict[str, ChannelService] = {}
        self._active_channels: set[str] = set()
        self._registered_provider_types: dict[
            str,
            tuple[Callable[[dict[str, Any]], ChatProvider], dict[str, Any] | None, str],
        ] = {}
        self._active_provider_types: set[str] = set()
        self._supplement_registry = supplement_registry
        self._registered_supplements: dict[str, PromptSupplementEntry] = {}
        self._active_supplements: set[str] = set()
        self._status_provider_registry = status_provider_registry
        self._webhost_service = webhost_service
        self._task_manager = task_manager
        self._document_store_manager = document_store_manager
        self._temp_file_service = temp_file_service
        self._registered_status_providers: dict[
            str, Any
        ] = {}  # global_key -> StatusProviderEntry
        self._active_status_providers: set[str] = set()
        self._webhook_registrations: list[_WebhookRegistration] = []
        self._desktop_surface_registry = desktop_surface_registry
        self._registered_desktop_surface_providers: dict[str, Any] = {}
        self._active_desktop_surface_providers: set[str] = set()
        self._page_handlers: dict[
            str, Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
        ] = {}

    # ── Messaging ──────────────────────────────────────

    async def identity_claim(
        self, action: str, *, account_key: str = "", candidate_id: str = ""
    ) -> dict[str, Any]:
        """Self-service claims. The counterparty confirms with a literal command."""
        from nahida_bot.core.context import current_session, current_agent_run
        from nahida_bot.identity.models import AccountKey

        self._permissions.check_memory_write()
        ctx = current_session.get()
        run = current_agent_run.get()
        if (
            ctx is None
            or not ctx.actor_account_key
            or ctx.origin in {"cron_trigger", "proactive_join"}
            or (run is not None and run.depth > 0)
        ):
            raise ValueError("identity claims require a direct authenticated user turn")
        actor = str(AccountKey.parse(ctx.actor_account_key))
        app = self._event_bus.context.app
        resolver = getattr(app, "_identity_resolver", None)
        store = getattr(app, "_identity_store", None)
        if store is None or resolver is None or not resolver.enabled:
            raise ValueError("identity resolution is disabled")
        mutations = store.mutations
        if action == "list":
            return {"candidates": await mutations.candidates(actor)}
        if action == "propose":
            inbound = ctx.inbound_message
            if inbound is None or not inbound.text.strip():
                raise ValueError("a user statement is required")
            result = await mutations.propose(
                actor,
                account_key,
                {
                    "message_id": inbound.message_id,
                    "session_id": ctx.session_id,
                    "statement": inbound.text[:2000],
                },
            )
            result["confirmation"] = (
                f"From {result['target_account']}, send /identity confirm {result['candidate_id']}"
            )
            return result
        if action in {"confirm", "revoke"}:
            expected = ["/identity", action] + (
                [candidate_id] if action == "confirm" else []
            )
            actual = (
                ctx.inbound_message.text.strip().split() if ctx.inbound_message else []
            )
            if actual != expected:
                raise ValueError(
                    "confirmation/revocation requires the exact /identity command from the account owner"
                )
        if action in {"confirm", "reject"}:
            return await mutations.resolve(
                candidate_id, actor, confirm=action == "confirm"
            )
        if action == "revoke":
            return {
                "account_key": actor,
                "unlinked": await mutations.unlink(actor, actor),
            }
        raise ValueError("unknown identity claim action")

    async def identity_manage(
        self,
        action: str,
        *,
        person_id: str = "",
        display_name: str = "",
        account_key: str = "",
    ) -> dict[str, Any]:
        """Run an audited, admin-only identity management operation."""
        from nahida_bot.core.context import current_session
        from nahida_bot.identity.management import IdentityManager

        app = self._event_bus.context.app
        store = getattr(app, "_identity_store", None)
        gate = getattr(app, "_authorization_gate", None)
        ctx = current_session.get()
        actor = ctx.actor_account_key if ctx is not None else ""
        if gate is not None:
            gate.authorize("identity_manage", actor)
        if store is None:
            raise RuntimeError("identity store is not initialized")
        manager = IdentityManager(store)

        if action == "list":
            people = await store.list_people()
            return {
                "people": [
                    {
                        "person_id": person.person_id,
                        "display_name": person.display_name,
                        "accounts": [
                            item.account_key
                            for item in await store.list_accounts(person.person_id)
                        ],
                    }
                    for person in people
                ]
            }
        if action == "observations":
            observations = await store.list_observations(
                account_key=account_key,
                limit=50,
            )
            return {
                "observations": [
                    {
                        "account_key": item.account_key,
                        "chat_address": item.chat_address,
                        "display_name": item.display_name,
                    }
                    for item in observations
                ]
            }
        if action == "create":
            person = await manager.create_or_update_person(
                person_id=person_id,
                display_name=display_name,
                actor=actor,
            )
            return {"person_id": person.person_id, "display_name": person.display_name}
        if action == "link":
            link = await manager.link_account(
                account_key=account_key,
                person_id=person_id,
                actor=actor,
            )
            return {"account_key": link.account_key, "person_id": link.person_id}
        if action == "unlink":
            changed = await manager.unlink_account(account_key=account_key, actor=actor)
            return {"account_key": account_key, "unlinked": changed}
        raise ValueError(f"unknown identity action: {action}")

    def _admission_check(
        self, capability: str = "send_message"
    ) -> Callable[[], None] | None:
        """An old plugin instance cannot publish or start new work after disable."""
        from nahida_bot.core.channel_registry import ChannelRegistry

        if self._native_check is None and (
            not isinstance(self._channel_registry, ChannelRegistry)
            or self._channel_registry.coordination_store is None
        ):
            return None
        generation = self._generation

        def check() -> None:
            if not self._registrations_active or generation != self._generation:
                raise PermissionError("Plugin registration expired")
            if self._native_check:
                self._native_check(capability)

        return check

    async def send_message(
        self, target: str, message: OutboundMessage, *, channel: str = ""
    ) -> str:
        self._permissions.check_network_outbound(target)
        return await send_channel_message(
            self._channel_registry,
            channel,
            target,
            message,
            event_bus=self._event_bus,
            source=f"plugin:{self._plugin_id}",
            cleanup=self._cleanup_message_temp_files,
            admission_check=self._admission_check(),
        )

    async def create_temp_file(
        self,
        *,
        suffix: str = "",
        prefix: str = "",
        purpose: str = "",
        ttl_seconds: int = 3600,
    ) -> Any:
        """Allocate a plugin-scoped temporary file managed by the runtime."""
        if self._temp_file_service is None:
            raise RuntimeError("Managed temp file service is not available")
        return await self._temp_file_service.create_temp_file(
            plugin_id=self._plugin_id,
            suffix=suffix,
            prefix=prefix,
            purpose=purpose,
            ttl_seconds=ttl_seconds,
        )

    async def cleanup_temp_files(self, *, expired_only: bool = True) -> int:
        """Clean this plugin's managed temporary files."""
        if self._temp_file_service is None:
            return 0
        return await self._temp_file_service.cleanup_plugin(
            self._plugin_id,
            expired_only=expired_only,
        )

    async def cleanup_temp_attachment(self, attachment: Any) -> bool:
        """Clean one managed temporary attachment."""
        if self._temp_file_service is None:
            return False
        return await self._temp_file_service.cleanup_attachment(
            attachment,
            ignore_cleanup_after_send=True,
        )

    async def _cleanup_message_temp_files(self, message: OutboundMessage) -> None:
        if self._temp_file_service is None or not message.attachments:
            return
        try:
            removed = await self._temp_file_service.cleanup_message(message)
            if removed:
                self._logger.debug(
                    "managed_temp_file.message_cleanup",
                    removed=removed,
                    attachment_count=len(message.attachments),
                )
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(
                "managed_temp_file.message_cleanup_failed",
                error=str(exc),
            )

    async def record_session_event(
        self,
        session_id: str,
        content: str,
        *,
        source: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        from nahida_bot.agent.memory.models import ConversationTurn

        if self._memory is None:
            return
        await self._memory.ensure_session(session_id)
        await self._memory.append_turn(
            session_id,
            ConversationTurn(
                role="system",
                content=content,
                source=source,
                metadata=metadata,
            ),
        )

    async def request_agent_response(
        self,
        message: InboundMessage,
        *,
        session_id: str = "",
        reason: str = "",
        instruction: str = "",
        observed_messages: tuple[InboundMessage, ...] = (),
        reply_to_message_id: str | None = None,
        attention_frame: AttentionFrame | None = None,
    ) -> None:
        """Ask the router to run the main agent for an observed group message."""
        self._permissions.check_event_emit("AgentResponseRequested")

        from nahida_bot.core.events import (
            AgentResponseRequested,
            AgentResponseRequestPayload,
        )

        address = _address_from_inbound_message(message)
        if not address.is_typed or address.target_type != "group":
            raise ValueError(
                "request_agent_response() only supports typed group chat addresses"
            )

        payload = AgentResponseRequestPayload(
            message=message,
            session_id=session_id or address.chat_key,
            chat_address=address,
            requester_plugin_id=self._plugin_id,
            reason=str(reason or "").strip(),
            instruction=str(instruction or "").strip(),
            observed_messages=tuple(observed_messages or ()),
            reply_to_message_id=reply_to_message_id,
            attention_frame=attention_frame,
        )
        result = await self._event_bus.publish(
            AgentResponseRequested(payload=payload, source=self._plugin_id)
        )
        if result.failures:
            first = result.failures[0]
            raise RuntimeError(
                "AgentResponseRequested was rejected by "
                f"{first.handler_name}: {first.error}"
            )
        self._logger.debug(
            "agent_response_requested",
            session_id=payload.session_id,
            chat_address=address.chat_key,
            reason_chars=len(payload.reason),
            instruction_chars=len(payload.instruction),
        )

    async def record_message_delivery(
        self,
        *,
        target: ChatAddress | str,
        text: str,
        source: str,
        delivery_mode: str = "",
        status: str = "sent",
        message_id: str = "",
        error: str = "",
        metadata: dict[str, Any] | None = None,
        source_session_id: str = "",
        source_chat_address: str = "",
        source_user_id: str = "",
    ) -> str:
        """Write an outbound delivery audit record without touching memory turns."""
        if self._message_delivery_store is None:
            return ""
        if isinstance(target, ChatAddress):
            address = target
        else:
            address = ChatAddress.parse(target)

        if not source_session_id or not source_chat_address or not source_user_id:
            from nahida_bot.core.context import current_session

            ctx = current_session.get()
            if ctx is not None:
                source_session_id = source_session_id or ctx.session_id
                source_user_id = source_user_id or getattr(ctx, "user_id", "")
                if not source_chat_address and ctx.chat_address is not None:
                    source_chat_address = ctx.chat_address.chat_key

        record = await self._message_delivery_store.record(
            target_chat_address=address.chat_key,
            platform=address.channel,
            target_type=address.target_type,
            target_id=address.target_id,
            source_session_id=source_session_id,
            source_chat_address=source_chat_address,
            source_user_id=source_user_id,
            source=source,
            delivery_mode=delivery_mode,
            status=status,
            message_id=message_id,
            text=text,
            error=error,
            metadata=metadata,
        )
        return record.delivery_id

    # ── Event Publishing ───────────────────────────────

    async def publish_event(self, event: Any) -> None:
        """Publish an event on the event bus."""
        await self._event_bus.publish(event)

    # ── Event System ───────────────────────────────────

    def on_event(self, event_type: type) -> Callable:
        """Decorator: register an event handler for this plugin."""

        def decorator(handler: Callable[..., Awaitable[None]]) -> Callable:
            self.subscribe(event_type, handler)
            return handler

        return decorator

    def subscribe(
        self,
        event_type: type,
        handler: Callable[..., Awaitable[None]],
    ) -> SubscriptionHandle:
        """Programmatic event subscription remembered across disable/enable."""
        registration = _EventRegistration(event_type=event_type, handler=handler)
        self._event_registrations.append(registration)
        if self._registrations_active:
            self._activate_event_registration(registration)
        return _StoredSubscriptionHandle(self, registration)

    # ── Tool Registration ──────────────────────────────

    def register_tool(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: Callable[..., Awaitable[str]],
        *,
        requires_admin: bool = False,
        scope: str = "",
        parallel_safe: bool = False,
    ) -> None:
        entry = ToolEntry(
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
            plugin_id=self._plugin_id,
            requires_admin=requires_admin,
            scope=scope,
            parallel_safe=parallel_safe,
        )
        if name in self._registered_tools:
            if self._registrations_active:
                self._registered_tools[name] = entry
                if name in self._active_tools:
                    self._tool_registry.unregister(name)
                    self._active_tools.discard(name)
                self._activate_tool(name)
                self._logger.debug("tool_reregistered", tool_name=name)
                return
            raise KeyError(
                f"Tool '{name}' is already registered by plugin '{self._plugin_id}'"
            )
        self._registered_tools[name] = entry
        if self._registrations_active:
            self._activate_tool(name)
        self._logger.debug("tool_registered", tool_name=name)

    def unregister_tool(self, name: str) -> bool:
        """Remove a previously registered tool by name.

        Returns ``True`` if the tool existed and was removed, ``False`` otherwise.
        Only tools owned by this plugin can be unregistered.
        """
        entry = self._registered_tools.pop(name, None)
        if entry is None:
            return False
        if name in self._active_tools:
            self._tool_registry.unregister(name)
            self._active_tools.discard(name)
        self._logger.debug("tool_unregistered", tool_name=name)
        return True

    def register_page_handler(
        self,
        page_id: str,
        handler: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        """Bind a declared admin page to a plugin-owned action handler."""
        if not any(
            page.id == page_id and page.target == "webui.admin"
            for page in self._manifest.contributes.pages
        ):
            raise ValueError(f"Undeclared WebUI admin page: {page_id}")
        if page_id in self._page_handlers:
            raise ValueError(f"Page handler already registered: {page_id}")
        self._page_handlers[page_id] = handler

    async def dispatch_page_action(
        self, page_id: str, action: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Called by the authenticated Gateway, never exposed as an agent tool."""
        if not self._registrations_active:
            raise RuntimeError("Plugin registrations are inactive")
        handler = self._page_handlers.get(page_id)
        if handler is None:
            raise LookupError("Plugin page has no action handler")
        return await handler(action, payload)

    # ── Service Registration ──────────────────────────

    def register_channel(self, channel: ChannelService) -> None:
        """Register a channel service implemented by this plugin."""
        if self._channel_registry is None:
            raise RuntimeError("Channel registry is not available")
        if not isinstance(channel, ChannelService):
            raise TypeError(
                f"register_channel() requires a ChannelService implementation, "
                f"got {type(channel).__name__!r} in plugin '{self._plugin_id}'"
            )
        self._permissions.check_network_inbound()
        channel_id = channel.channel_id
        if channel_id in self._registered_channels:
            raise KeyError(
                f"Channel '{channel_id}' is already registered by plugin "
                f"'{self._plugin_id}'"
            )
        self._registered_channels[channel_id] = channel
        if self._registrations_active:
            self._activate_channel(channel_id)
        self._logger.debug("channel_registered", channel_id=channel_id)

    def register_webhook_endpoint(
        self,
        path: str,
        handler: Callable[[WebhookRequest], Awaitable[WebhookResponse | None]],
        *,
        methods: tuple[str, ...] = ("POST",),
    ) -> WebhookHandle:
        """Register a plugin-owned raw HTTP webhook endpoint."""
        self._permissions.check_network_inbound()
        registration = _WebhookRegistration(
            path=path,
            handler=handler,
            methods=tuple(methods),
        )
        self._webhook_registrations.append(registration)
        if self._registrations_active:
            self._activate_webhook_registration(registration)
        self._logger.debug(
            "webhook_endpoint_registered",
            path=path,
            methods=list(methods),
        )
        return _StoredWebhookHandle(self, registration)

    def register_provider_type(
        self,
        type_key: str,
        factory: Callable[[dict[str, Any]], ChatProvider],
        *,
        config_schema: dict[str, Any] | None = None,
        description: str = "",
    ) -> None:
        """Register a runtime Provider type for configuration lookup."""
        if self._manifest.load_phase not in _PROVIDER_ALLOWED_PHASES:
            raise RuntimeError(
                "Provider types may only be registered from pre-agent plugins "
                f"(plugin '{self._plugin_id}' has load_phase={self._manifest.load_phase!r})"
            )
        if type_key in self._registered_provider_types:
            raise KeyError(
                f"Provider type '{type_key}' is already registered by plugin "
                f"'{self._plugin_id}'"
            )
        self._registered_provider_types[type_key] = (
            factory,
            config_schema,
            description,
        )
        if self._registrations_active:
            self._activate_provider_type(type_key)
        self._logger.debug("provider_type_registered", provider_type=type_key)

    # ── Desktop Surface Registration ───────────────────

    def register_desktop_surface_provider(
        self,
        surface_id: str,
        handler: Callable[..., Awaitable[Any]],
    ) -> None:
        """Register one manifest-declared, host-rendered Desktop surface."""
        declaration = next(
            (
                item
                for item in self._manifest.contributes.desktop_surfaces
                if item.id == surface_id
            ),
            None,
        )
        if declaration is None:
            raise PermissionDenied(
                f"Plugin '{self._plugin_id}' did not declare Desktop surface "
                f"'{surface_id}' in contributes.desktop_surfaces"
            )
        if surface_id in self._registered_desktop_surface_providers:
            raise KeyError(
                f"Desktop surface '{surface_id}' is already registered by plugin "
                f"'{self._plugin_id}'"
            )

        from nahida_bot.plugins.desktop_surfaces import DesktopSurfaceProviderEntry

        entry = DesktopSurfaceProviderEntry(
            plugin_id=self._plugin_id,
            surface_id=surface_id,
            target=declaration.target,
            kind=declaration.kind,
            priority=declaration.priority,
            handler=handler,
        )
        self._registered_desktop_surface_providers[surface_id] = entry
        if self._registrations_active:
            self._activate_desktop_surface_provider(surface_id)
        self._logger.debug("desktop_surface_registered", surface_id=surface_id)

    def unregister_desktop_surface_provider(self, surface_id: str) -> bool:
        entry = self._registered_desktop_surface_providers.pop(surface_id, None)
        if entry is None:
            return False
        if (
            surface_id in self._active_desktop_surface_providers
            and self._desktop_surface_registry is not None
        ):
            self._desktop_surface_registry.unregister(self._plugin_id, surface_id)
            self._active_desktop_surface_providers.discard(surface_id)
        return True

    def request_desktop_surface_refresh(self, surface_id: str) -> None:
        if surface_id not in self._registered_desktop_surface_providers:
            raise KeyError(
                f"Desktop surface '{surface_id}' is not registered by plugin "
                f"'{self._plugin_id}'"
            )
        if (
            surface_id in self._active_desktop_surface_providers
            and self._desktop_surface_registry is not None
        ):
            self._desktop_surface_registry.refresh(self._plugin_id, surface_id)

    # ── Prompt Supplement Registration ─────────────────

    def register_prompt_supplement(
        self,
        key: str,
        instruction: str,
        *,
        channel: str | None = None,
        filter: Callable[..., bool] | None = None,
    ) -> None:
        """Register a supplemental instruction to inject into the system prompt."""
        global_key = f"{self._plugin_id}:{key}"
        entry = PromptSupplementEntry(
            key=global_key,
            instruction=instruction,
            plugin_id=self._plugin_id,
            channel=channel,
            filter=filter,
        )
        if global_key in self._registered_supplements:
            raise KeyError(
                f"Prompt supplement '{key}' is already registered by plugin "
                f"'{self._plugin_id}'"
            )
        self._registered_supplements[global_key] = entry
        if self._registrations_active:
            self._activate_supplement(global_key)
        self._logger.debug("prompt_supplement_registered", supplement_key=key)

    def unregister_prompt_supplement(self, key: str) -> bool:
        """Remove a previously registered prompt supplement. Returns True if found."""
        global_key = f"{self._plugin_id}:{key}"
        entry = self._registered_supplements.pop(global_key, None)
        if entry is None:
            return False
        if global_key in self._active_supplements:
            if self._supplement_registry is not None:
                self._supplement_registry.unregister(global_key)
            self._active_supplements.discard(global_key)
        self._logger.debug("prompt_supplement_unregistered", supplement_key=key)
        return True

    def _activate_supplement(self, global_key: str) -> None:
        if global_key in self._active_supplements:
            return
        if self._supplement_registry is None:
            raise RuntimeError("Prompt supplement registry is not available")
        self._supplement_registry.register(self._registered_supplements[global_key])
        self._active_supplements.add(global_key)

    def register_context_provider(self, key: str, handler: Any) -> None:
        """Use supplement lifecycle while keeping volatile data out of system."""
        global_key = f"{self._plugin_id}:{key}"
        if global_key in self._registered_supplements:
            raise KeyError(f"Context provider {key!r} already registered")
        self._registered_supplements[global_key] = PromptSupplementEntry(
            key=global_key,
            instruction="",
            plugin_id=self._plugin_id,
            context_provider=handler,
        )
        if self._registrations_active:
            self._activate_supplement(global_key)

    # ── Status Provider Registration ──────────────────

    def register_status_provider(
        self,
        key: str,
        handler: Callable[..., Awaitable[str | None]],
        *,
        label: str = "",
    ) -> None:
        """Register a provider that contributes text to /status output."""
        from nahida_bot.plugins.registry import StatusProviderEntry

        global_key = f"{self._plugin_id}:{key}"
        entry = StatusProviderEntry(
            key=global_key,
            label=label or key,
            handler=handler,
            plugin_id=self._plugin_id,
        )
        if global_key in self._registered_status_providers:
            raise KeyError(
                f"Status provider '{key}' is already registered by plugin "
                f"'{self._plugin_id}'"
            )
        self._registered_status_providers[global_key] = entry
        if self._registrations_active:
            self._activate_status_provider(global_key)
        self._logger.debug("status_provider_registered", provider_key=key)

    def unregister_status_provider(self, key: str) -> bool:
        """Remove a previously registered status provider. Returns True if found."""
        global_key = f"{self._plugin_id}:{key}"
        entry = self._registered_status_providers.pop(global_key, None)
        if entry is None:
            return False
        if global_key in self._active_status_providers:
            if self._status_provider_registry is not None:
                self._status_provider_registry.unregister(global_key)
            self._active_status_providers.discard(global_key)
        self._logger.debug("status_provider_unregistered", provider_key=key)
        return True

    def _activate_status_provider(self, global_key: str) -> None:
        if global_key in self._active_status_providers:
            return
        if self._status_provider_registry is None:
            raise RuntimeError("Status provider registry is not available")
        self._status_provider_registry.register(
            self._registered_status_providers[global_key]
        )
        self._active_status_providers.add(global_key)

    async def collect_status_providers(
        self,
        *,
        session_id: str,
        chat_key: str,
    ) -> list[str]:
        """Collect text blocks from all registered status providers.

        Returns a list of non-None text blocks, one per provider.
        """
        if self._status_provider_registry is None:
            return []
        results: list[str] = []
        for entry in self._status_provider_registry.all():
            try:
                text = await entry.handler(session_id=session_id, chat_key=chat_key)
                if text:
                    results.append(text)
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(
                    "status_provider_error",
                    provider_key=entry.key,
                    error=f"{type(exc).__name__}: {exc}",
                )
        return results

    @property
    def scheduler_service(self) -> Any | None:
        return self._scheduler_service

    # ── Command Registration ───────────────────────────

    def register_command(
        self,
        name: str,
        handler: Callable[..., Awaitable[CommandHandlerResult]],
        *,
        description: str = "",
        aliases: list[str] | None = None,
        arguments: Sequence[CommandArgument] | None = None,
    ) -> None:
        alias_tuple = tuple(aliases or [])
        command_names = (name, *alias_tuple)
        seen_command_names: set[str] = set()
        for command_name in command_names:
            if command_name in seen_command_names:
                raise KeyError(
                    f"Command name or alias '{command_name}' is duplicated in "
                    f"plugin '{self._plugin_id}'"
                )
            seen_command_names.add(command_name)
            if command_name in self._registered_command_names:
                existing = self._registered_command_names[command_name]
                raise KeyError(
                    f"Command name or alias '{command_name}' is already "
                    f"registered by plugin '{self._plugin_id}' "
                    f"for command '{existing}'"
                )
        self._registered_commands[name] = CommandEntry(
            name=name,
            handler=handler,
            description=description,
            aliases=alias_tuple,
            plugin_id=self._plugin_id,
            arguments=tuple(arguments or ()),
        )
        for command_name in command_names:
            self._registered_command_names[command_name] = name
        if self._registrations_active:
            self._activate_command(name)
        self._logger.debug("command_registered", command_name=name)

    # ── Memory ─────────────────────────────────────────

    def _memory_service(self) -> Any | None:
        """Lazily build the unified :class:`MemoryService` over ``self._memory``.

        Returns ``None`` when no memory store is wired. The service owns the
        identity-aware read cascade, the soft-scope public recall, the write
        policy, and the Markdown projection, so this bridge (and the future REST
        route) stay thin adapters over the same implementation.
        """
        if self._memory is None:
            return None
        if self._memory_service_cache is None:
            from nahida_bot.agent.memory.service import MemoryService

            self._memory_service_cache = MemoryService(
                self._memory,
                soft_scope=self._memory_soft_scope,
            )
        return self._memory_service_cache

    @asynccontextmanager
    async def _memory_mutation_scope(
        self, capability: str
    ) -> AsyncIterator[dict[str, Callable[[], None]]]:
        app = self._event_bus.context.app
        maintenance = getattr(app, "memory_postprocessor", None)
        async with (
            maintenance.mutation()
            if isinstance(maintenance, PostprocessQueue)
            else nullcontext()
        ):
            if self._native_check is not None:
                self._native_check(capability)
            yield self._write_guard(capability)

    def _guarded_sqlite(self, memory: object) -> TypeGuard[SQLiteMemoryStore]:
        """Preserve legacy backends' method signatures and operator writes."""
        if self._native_check is None:
            return False
        from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore

        return isinstance(memory, SQLiteMemoryStore)

    async def memory_browse(
        self,
        category: str,
        query: str = "",
        *,
        limit: int = 10,
        account_key: str = "",
        preference_key: str = "",
    ) -> list[MemoryRef]:
        from nahida_bot.core.context import current_session
        from nahida_bot.agent.memory.subjects import MEMORY_CATEGORIES
        from nahida_bot.agent.memory.rendering import memory_ref_metadata
        from nahida_bot.identity.models import AccountKey

        self._permissions.check_memory_read()
        service, ctx = self._memory_service(), current_session.get()
        if category not in MEMORY_CATEGORIES:
            raise ValueError("unknown memory category")
        if service is None or ctx is None:
            return []
        sections = await service.context_items(
            ctx=ctx,
            participants=[str(AccountKey.parse(account_key))] if account_key else None,
            category=category,
            query=query,
            limit_per_category=min(max(limit, 0), 50),
            preference_key=preference_key,
        )
        return [
            MemoryRef(
                key=item.item_id,
                content=item.content,
                score=item.score,
                metadata=memory_ref_metadata(item),
            )
            for item in sections.get(category, [])
        ]

    async def memory_get(
        self, item_ids: list[str], *, include_related: bool = True
    ) -> list[MemoryRef]:
        self._permissions.check_memory_read()
        from nahida_bot.core.context import current_session
        from nahida_bot.agent.memory.rendering import memory_ref_metadata

        service = self._memory_service()
        if service is None:
            return []
        items = await service.get_items_for_context(
            item_ids, ctx=current_session.get(), include_related=include_related
        )
        return [
            MemoryRef(
                key=item.item_id,
                content=item.content,
                score=item.score,
                metadata=memory_ref_metadata(item),
            )
            for item in items
        ]

    async def memory_context(
        self, messages: tuple[InboundMessage, ...], *, session_id: str = ""
    ) -> dict[str, list[MemoryRef]]:
        """Plugin-only observed-event read, including passive turns without a live session."""
        from nahida_bot.core.context import SessionContext
        from nahida_bot.core.message_context import context_from_inbound
        from nahida_bot.core.chat_address import ChatAddress
        from nahida_bot.agent.memory.rendering import memory_ref_metadata

        self._permissions.check_memory_read()
        if not self._automatic_memory_recall_enabled():
            return {}
        service = self._memory_service()
        if service is None or not messages:
            return {}
        event = context_from_inbound(messages[-1])
        if (
            not event.channel
            or not event.chat_id
            or event.chat_type not in {"private", "group"}
        ):
            return {}
        address = ChatAddress.from_inbound(
            event.channel, event.chat_id, chat_type=event.chat_type
        )
        actor = f"{event.channel}:user:{event.sender_id}" if event.sender_id else ""
        app = self._event_bus.context.app
        store = getattr(app, "_identity_store", None)
        resolver = getattr(app, "_identity_resolver", None)
        person_id = None
        if actor and store is not None and resolver is not None and resolver.enabled:
            person_id, _ = await store.resolve_account(actor)
        ctx = SessionContext(
            platform=event.channel,
            chat_id=event.chat_id,
            session_id=session_id or address.chat_key,
            chat_address=address,
            sender_account_key=actor,
            person_id=person_id,
        )
        participants = []
        for message in messages[-24:]:
            participant = context_from_inbound(message)
            if (participant.channel, participant.chat_id, participant.chat_type) == (
                event.channel,
                event.chat_id,
                event.chat_type,
            ) and participant.sender_id:
                participants.append(f"{event.channel}:user:{participant.sender_id}")
        sections = await service.context_items(ctx=ctx, participants=participants)
        return {
            name: [
                MemoryRef(
                    key=item.item_id,
                    content=item.content,
                    score=item.score,
                    metadata=memory_ref_metadata(item),
                )
                for item in items
            ]
            for name, items in sections.items()
        }

    async def memory_search(self, query: str, *, limit: int = 5) -> list[MemoryRef]:
        self._permissions.check_memory_read()
        service = self._memory_service()
        if service is None:
            return []
        from nahida_bot.core.context import current_session

        session_ctx = current_session.get()
        session_id = getattr(session_ctx, "session_id", "") if session_ctx else ""
        app = self._event_bus.context.app
        cfg = getattr(
            getattr(getattr(app, "settings", None), "memory", None), "retrieval", None
        )
        provider = getattr(app, "_memory_embedding_provider", None)
        results = await service.retrieve(
            query,
            ctx=session_ctx,
            session_id=session_id,
            limit=limit,
            embedding_provider=provider,
            vector_index=getattr(app, "_memory_vector_index", None),
            fts_enabled=getattr(cfg, "fts_enabled", True) is not False,
            vector_enabled=getattr(cfg, "vector_enabled", False) is True
            and provider is not None,
            hybrid_enabled=getattr(cfg, "hybrid_enabled", True) is not False,
        )
        items = [result.raw for result in results if result.raw is not None]
        from nahida_bot.agent.memory.rendering import memory_ref_metadata

        return [
            MemoryRef(
                key=item.item_id,
                content=item.content,
                score=item.score,
                metadata=memory_ref_metadata(item),
            )
            for item in items
        ]

    async def memory_list_items(
        self,
        *,
        scope_type: str | None = "__global__",
        scope_id: str | None = "__global__",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List durable memory items for an operator-side scan.

        Admin-surface read: unfiltered by sensitivity (``None`` matches every
        scope type/id). The dreaming→KB promoter is the current consumer and
        applies its own public/portable/kind/confidence gate; any future
        consumer must apply its own visibility policy before exposing results.
        """
        self._permissions.check_memory_read()
        service = self._memory_service()
        if service is None:
            return []
        items = await service.list_items(
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )
        return [
            {
                "item_id": item.item_id,
                "scope_type": item.scope_type,
                "scope_id": item.scope_id,
                "kind": item.kind,
                "title": item.title,
                "content": item.content,
                "status": item.status,
                "confidence": item.confidence,
                "sensitivity": item.sensitivity,
                "metadata": dict(item.metadata or {}),
            }
            for item in items
        ]

    async def search_chat_history(
        self,
        query: str,
        *,
        chat_address: str = "",
        role: str = "",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search raw conversation turns across ALL sessions (soft-gated).

        Wraps the memory service's cross-session LIKE search over every role
        (user / assistant / system). Intentionally has NO permission check and
        NO scope restriction: the gating is a soft prompt in the tool
        description (memory is soft context; the worst case is saying the wrong
        thing, per person-identity-system.md §2.5). Returns raw rows; the caller
        (tool handler) sanitizes before showing the model.
        """
        service = self._memory_service()
        if service is None:
            return []
        records = await service.search_turns(
            query,
            chat_address=chat_address,
            role=role,
            limit=limit,
        )
        # Normalize MemoryRecord objects into plain dicts so tool handlers can
        # treat results uniformly without importing the memory dataclass shape.
        results: list[dict[str, Any]] = []
        for record in records:
            turn = getattr(record, "turn", None)
            created_at = getattr(turn, "created_at", None) if turn else None
            if created_at is not None and hasattr(created_at, "isoformat"):
                created_str = cast(Any, created_at).isoformat()
            else:
                created_str = str(created_at) if created_at else ""
            results.append(
                {
                    "session_id": getattr(record, "session_id", "") or "",
                    "role": getattr(turn, "role", "") if turn else "",
                    "content": getattr(turn, "content", "") if turn else "",
                    "created_at": created_str,
                }
            )
        return results

    async def recall_cross_chat(
        self,
        query: str,
        *,
        chat_address: str = "",
        limit: int = 8,
        allowed_chats: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Intent-triggered cross-chat recall fused across retrieval sources.

        Fuses two legs with weighted RRF via ``RetrievalService.retrieve_fused``:
        durable memory items admitted cross-scope ONLY when public AND portable
        (the soft-scope policy — fail closed, 宁可不召回也不泄漏), and raw
        conversation turns across sessions (the same raw-turn base as
        ``search_chat_history``; raw turns are soft-gated by the calling tool's
        description, not filtered here). Results are dicts annotated with
        source/scope/sensitivity so the tool can render provenance; they are
        soft context for the current turn, never a hard injection. Returns []
        when cross-chat recall is disabled or memory is unavailable.

        ``allowed_chats`` narrows the raw-turn leg to that chat set (used for
        chat-domain scoped, non-admin senders); when it is ``None`` the turns
        leg spans all sessions. An explicit ``chat_address`` takes precedence.
        """
        if not self._memory_cross_chat_enabled:
            return []
        if not query.strip() or limit <= 0:
            return []
        if self._memory is None:
            return []

        from nahida_bot.agent.memory.scope import (
            SCOPE_ID_GLOBAL,
            SCOPE_TYPE_CHAT,
            SCOPE_TYPE_GLOBAL,
        )
        from nahida_bot.agent.retrieval.adapters import (
            ConversationTurnsRetrievalAdapter,
            MemoryStoreRetrievalAdapter,
        )
        from nahida_bot.agent.retrieval.models import (
            RetrievalRequest,
            RetrievalScope,
        )
        from nahida_bot.agent.retrieval.service import RetrievalService

        if chat_address:
            turn_scopes = (
                RetrievalScope(scope_type=SCOPE_TYPE_CHAT, scope_id=chat_address),
            )
        elif allowed_chats is not None:
            turn_scopes = tuple(
                RetrievalScope(scope_type=SCOPE_TYPE_CHAT, scope_id=chat)
                for chat in allowed_chats
                if chat
            )
        else:
            turn_scopes = ()
        service = RetrievalService(
            {
                "memory": MemoryStoreRetrievalAdapter(
                    memory_store=self._memory,
                    soft_scope=True,
                ),
                "conversation_turns": ConversationTurnsRetrievalAdapter(
                    memory_store=self._memory,
                ),
            }
        )
        results = await service.retrieve_fused(
            [
                (
                    "memory",
                    RetrievalRequest(
                        query=query,
                        source_type="memory",
                        limit=limit,
                        scope=RetrievalScope(
                            scope_type=SCOPE_TYPE_GLOBAL, scope_id=SCOPE_ID_GLOBAL
                        ),
                        fts_enabled=True,
                        vector_enabled=False,
                    ),
                ),
                (
                    "conversation_turns",
                    RetrievalRequest(
                        query=query,
                        source_type="conversation_turns",
                        limit=limit,
                        scopes=turn_scopes,
                        fts_enabled=True,
                    ),
                ),
            ],
            limit=limit,
            weights=self._memory_cross_chat_weights or None,
        )
        payload: list[dict[str, Any]] = []
        for result in results:
            provenance = result.provenance
            payload.append(
                {
                    "source_type": result.source_type,
                    "result_id": result.result_id,
                    "title": result.title,
                    "content": result.text,
                    "score": result.score,
                    "mode": result.mode,
                    "scope_type": provenance.scope_type if provenance else "",
                    "scope_id": provenance.scope_id if provenance else "",
                    "session_id": str(result.metadata.get("session_id", "")),
                    "chat_key": str(result.metadata.get("chat_key", "")),
                    "role": str(result.metadata.get("role", "")),
                    "created_at": str(result.metadata.get("created_at", "")),
                    "kind": str(result.metadata.get("kind", "")),
                    "sensitivity": str(result.metadata.get("sensitivity", "")),
                    "turn_source": str(result.metadata.get("turn_source", "")),
                    "attribution": result.metadata.get("attribution", {}),
                    "message_context": result.metadata.get("message_context", {}),
                }
            )
        return payload

    def _history_target(self, chat: str, session_id: str) -> tuple[str, str]:
        """Resolve and authorize the same target for every history query."""
        from nahida_bot.core.chat_address import chat_key_from_session_id
        from nahida_bot.core.context import current_session

        ctx = current_session.get()
        if ctx is None:
            raise PermissionError("History requires a bound session")
        address = ctx.chat_address
        origin = address.chat_key if address and address.is_typed else ""
        if not origin:
            # Opaque sessions can be read by exact ID only.
            if (
                not ctx.session_id
                or chat
                or (session_id and session_id != ctx.session_id)
            ):
                raise PermissionError("History requires a bound chat or session")
            return "", ctx.session_id
        target = chat_key_from_session_id(session_id) if session_id else chat or origin
        if chat and chat != target:
            raise PermissionError("Inconsistent history selection")
        if target != origin:
            if self._plugin_id != "builtin-commands":
                raise PermissionError("History outside the current chat")
            if self._native_check is not None:
                self._native_check("message_router")
            gate = getattr(self._event_bus.context.app, "_authorization_gate", None)
            if not gate or not (
                gate.is_admin(ctx.actor_account_key)
                or target in gate.allowed_chats_for(origin)
            ):
                raise PermissionError("History outside the current chat domain")
        return ("", session_id) if session_id else (target, "")

    async def read_chat_history(
        self,
        *,
        mode: str = "recent",
        chat_address: str = "",
        session_id: str = "",
        query: str = "",
        message_id: str = "",
        since: datetime | None = None,
        until: datetime | None = None,
        before_turn_id: int | None = None,
        before: int = 5,
        after: int = 5,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Read a structured chronological chat slice for agent recall."""
        self._permissions.check_memory_read()
        chat_address, session_id = self._history_target(chat_address, session_id)
        service = self._memory_service()
        if service is None:
            return []

        records: list[Any]
        if mode == "around_message":
            anchor = await service.find_turn_by_message_id(
                message_id,
                chat_address=chat_address,
                session_id=session_id,
            )
            if anchor is None:
                return []
            records = await service.read_turns_around(
                anchor.turn_id,
                chat_address=chat_address,
                session_id=session_id,
                before=before,
                after=after,
            )
        elif mode == "search":
            hits = await service.read_chat_turns(
                chat_address=chat_address,
                session_id=session_id,
                query=query,
                before_turn_id=before_turn_id,
                limit=limit,
            )
            if before <= 0 and after <= 0:
                records = hits
            else:
                expanded: dict[int, Any] = {}
                for hit in hits:
                    neighbors = await service.read_turns_around(
                        hit.turn_id,
                        chat_address=chat_address,
                        session_id=session_id,
                        before=before,
                        after=after,
                    )
                    expanded.update({record.turn_id: record for record in neighbors})
                records = sorted(
                    expanded.values(),
                    key=lambda record: (record.turn.created_at, record.turn_id),
                )
        else:
            records = await service.read_chat_turns(
                chat_address=chat_address,
                session_id=session_id,
                since=since,
                until=until,
                before_turn_id=before_turn_id,
                limit=limit,
            )

        scope = session_id or chat_address
        if records and scope:
            try:
                address = SessionKey.parse(scope).address
            except ValueError:
                address = None
            if address is not None and address.target_type == "group":
                rows = [
                    {
                        **self._chat_history_record(record),
                        "event_at": sent_at.isoformat(),
                    }
                    for record, sent_at in order_group_history(records, address.channel)
                ]
                rows[0]["older_page_before_turn_id"] = min(
                    record.turn_id for record in records
                )
                return rows
        return [self._chat_history_record(record) for record in records]

    @staticmethod
    def _chat_history_record(record: Any) -> dict[str, Any]:
        turn = record.turn
        metadata = turn.metadata if isinstance(turn.metadata, dict) else {}
        context = metadata.get("message_context")
        if not isinstance(context, dict):
            context = {}
        return {
            "turn_id": record.turn_id,
            "session_id": record.session_id,
            "role": turn.role,
            "source": turn.source,
            "content": turn.content,
            "created_at": turn.created_at.isoformat(),
            "message_id": str(
                metadata.get("message_id") or context.get("message_id") or ""
            ),
            "reply_to": str(
                metadata.get("reply_to") or context.get("reply_to_message_id") or ""
            ),
            "sender_id": str(context.get("sender_id") or ""),
            "sender_display_name": str(context.get("sender_display_name") or ""),
            "chat_type": str(context.get("chat_type") or ""),
            "chat_id": str(context.get("chat_id") or ""),
            "observed_only": metadata.get("observed_only") is True,
            "trigger_kind": str(metadata.get("trigger_kind") or ""),
        }

    async def search_chats(
        self, name: str, *, platform: str = ""
    ) -> list[dict[str, Any]]:
        """Fuzzy-search observed chat/group names → ChatAddress list.

        Backed by the chat_metadata table populated at the router. Observe-only
        (no live channel list API). Returns rows with chat_address / display_name
        / platform / last_seen_at. Empty list if no store is wired.
        """
        if self._chat_metadata_store is None or not name:
            return []
        search_by_name = getattr(self._chat_metadata_store, "search_by_name", None)
        if not callable(search_by_name):
            return []
        return await cast(Any, search_by_name)(name, platform=platform)

    async def get_chat_names(self, chat_keys: list[str]) -> dict[str, str]:
        """Bulk-resolve ``{chat_key: display_name}`` from observed chat metadata.

        Returns an empty map if no store is wired or no keys resolve.
        """
        if self._chat_metadata_store is None or not chat_keys:
            return {}
        get_many = getattr(self._chat_metadata_store, "get_many", None)
        if not callable(get_many):
            return {}
        return await cast(Any, get_many)(chat_keys)

    async def memory_store(
        self, key: str, content: str, *, metadata: dict[str, Any] | None = None
    ) -> str | None:
        self._permissions.check_memory_write()
        service = self._memory_service()
        if service is None:
            return
        from nahida_bot.core.context import current_session

        session_ctx = current_session.get()
        session_id = getattr(session_ctx, "session_id", "") if session_ctx else ""
        async with self._memory_mutation_scope("memory_store") as auth:
            item_id = await service.store_item(
                key,
                content,
                ctx=session_ctx,
                session_id=session_id,
                metadata=metadata,
                **auth,
            )
        self._logger.debug(
            "memory_store_called", key=key, item_id=item_id, backend="items"
        )
        return item_id

    async def memory_update(
        self,
        item_id: str,
        content: str,
        *,
        key: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        self._permissions.check_memory_write()
        service = self._memory_service()
        if service is None:
            return None
        from nahida_bot.core.context import current_session

        session_ctx = current_session.get()
        session_id = getattr(session_ctx, "session_id", "") if session_ctx else ""
        async with self._memory_mutation_scope("memory_update") as auth:
            replacement_id = await service.update_item_for_context(
                item_id,
                content,
                key=key,
                ctx=session_ctx,
                session_id=session_id,
                metadata=metadata,
                **auth,
            )
        self._logger.debug(
            "memory_update_called",
            item_id=item_id,
            replacement_id=replacement_id or "",
        )
        return replacement_id

    async def memory_archive(self, item_id: str) -> bool:
        self._permissions.check_memory_write()
        self._logger.info(
            "memory_archive_denied", item_id=item_id, reason="operator_only"
        )
        return False

    def _automatic_memory_recall_enabled(self) -> bool:
        settings = getattr(self._event_bus.context.app, "settings", None)
        memory = getattr(settings, "memory", None)
        retrieval = getattr(memory, "retrieval", None)
        return getattr(retrieval, "automatic_recall_enabled", False) is True

    # ── Plugin Data Store ─────────────────────────────

    async def plugin_data_get(self, key: str) -> Any | None:
        """Read a value from this plugin's data store."""
        self._permissions.check_plugin_data_read()
        if self._plugin_data_repo is None:
            raise RuntimeError("Plugin data store is not available")
        return await self._plugin_data_repo.get(self._plugin_id, key)

    async def plugin_data_set(self, key: str, value: Any) -> None:
        """Write a value to this plugin's data store."""
        self._permissions.check_plugin_data_write()
        if self._plugin_data_repo is None:
            raise RuntimeError("Plugin data store is not available")
        await self._plugin_data_repo.set(
            self._plugin_id, key, value, **self._write_guard("plugin_data_set")
        )

    async def plugin_data_delete(self, key: str) -> bool:
        """Delete a key from this plugin's data store."""
        self._permissions.check_plugin_data_write()
        if self._plugin_data_repo is None:
            raise RuntimeError("Plugin data store is not available")
        return await self._plugin_data_repo.delete(
            self._plugin_id, key, **self._write_guard("plugin_data_delete")
        )

    async def plugin_data_list(self, prefix: str = "") -> dict[str, Any]:
        """List key-value pairs, optionally filtered by key prefix."""
        self._permissions.check_plugin_data_read()
        if self._plugin_data_repo is None:
            raise RuntimeError("Plugin data store is not available")
        if prefix:
            return await self._plugin_data_repo.get_by_prefix(self._plugin_id, prefix)
        return await self._plugin_data_repo.get_all(self._plugin_id)

    # ── Plugin Secret Store ───────────────────────────

    async def plugin_secret_get(self, key: str) -> str | None:
        """Retrieve one opaque secret owned by this plugin."""
        self._permissions.check_plugin_secrets_read()
        if self._plugin_secret_repo is None:
            raise RuntimeError("Plugin secret store is not available")
        return await self._plugin_secret_repo.get(self._plugin_id, key)

    async def plugin_secret_set(self, key: str, secret: str) -> None:
        """Store one opaque secret owned by this plugin."""
        self._permissions.check_plugin_secrets_write()
        if self._plugin_secret_repo is None:
            raise RuntimeError("Plugin secret store is not available")
        await self._plugin_secret_repo.set(
            self._plugin_id, key, secret, **self._write_guard("plugin_secret_set")
        )

    async def plugin_secret_delete(self, key: str) -> bool:
        """Delete one opaque secret owned by this plugin."""
        self._permissions.check_plugin_secrets_write()
        if self._plugin_secret_repo is None:
            raise RuntimeError("Plugin secret store is not available")
        return await self._plugin_secret_repo.delete(
            self._plugin_id, key, **self._write_guard("plugin_secret_delete")
        )

    # ── Workspace ──────────────────────────────────────

    def _session_workspace_id(self) -> str | None:
        """Resolve the workspace id bound to the current run/session.

        Issue #40: workspace tools must operate on the workspace bound to the
        in-flight session (the subagent's delegated workspace, or the
        channel's workspace), not on the mutable process-global active
        workspace. Returns ``None`` when no session context is set or the
        session did not bind a workspace; callers fall back to the active
        workspace in that case for legacy compatibility.
        """
        from nahida_bot.core.context import current_session

        ctx = current_session.get()
        if ctx is None:
            return None
        return ctx.workspace_id

    async def workspace_read(self, path: str) -> str:
        self._permissions.check_filesystem_read("workspace")
        if self._workspace is None:
            return ""
        sandbox = self._workspace.get_sandbox(self._session_workspace_id())
        return sandbox.read_text(path)

    async def workspace_write(self, path: str, content: str) -> None:
        self._permissions.check_filesystem_write("workspace")
        if self._workspace is None:
            return
        sandbox = self._workspace.get_sandbox(self._session_workspace_id())
        sandbox.write_text(path, content)

    def resolve_workspace_path(self, path: str) -> str:
        """Resolve a workspace-relative path for local file attachment sends."""
        self._permissions.check_filesystem_read("workspace")
        if self._workspace is None:
            return ""
        sandbox = self._workspace.get_sandbox(self._session_workspace_id())
        return str(sandbox.resolve_safe_path(path))

    def get_workspace_binding(
        self, workspace_id: str | None = None
    ) -> tuple[str, str] | None:
        """Resolve ``(root_path, workspace_id)`` for exec/tool cwd anchoring.

        Resolution order (issue #40 / #58): explicit ``workspace_id`` →
        the workspace bound to the current session/run → the process-global
        active workspace → the default workspace. Tiers whose directory no
        longer exists are skipped instead of raising, so exec never
        silently inherits the bot process directory because of a stale
        active-workspace file. Returns ``None`` only when the workspace
        manager is unavailable.
        """
        if self._workspace is None:
            return None
        candidates: list[str] = []
        if workspace_id:
            candidates.append(workspace_id)
        session_workspace_id = self._session_workspace_id()
        if session_workspace_id:
            candidates.append(session_workspace_id)
        try:
            candidates.append(self._workspace.get_active_workspace().workspace_id)
        except Exception:
            # Corrupt/missing active pointer must not push exec back onto
            # the bot process directory; the default tier below catches it.
            pass
        default_workspace_id = self._workspace.default_workspace_id
        candidates.append(default_workspace_id)
        for candidate_id in candidates:
            try:
                path = self._workspace.workspace_path(candidate_id)
            except Exception:
                continue
            if path.is_dir():
                return (str(path), candidate_id)
        # Even the default directory vanished (deleted after boot): anchor
        # to its path anyway rather than the bot process directory — the
        # exec output reports the path verbatim so the failure is visible.
        return (
            str(self._workspace.workspace_path(default_workspace_id)),
            default_workspace_id,
        )

    def get_workspace_root(self, workspace_id: str | None = None) -> str | None:
        """Return the filesystem root path for a workspace.

        Thin wrapper over :meth:`get_workspace_binding`; never raises for a
        stale active-workspace pointer (falls back to the default
        workspace) and returns ``None`` only without a workspace manager.
        """
        binding = self.get_workspace_binding(workspace_id)
        return binding[0] if binding is not None else None

    # ── Logging ────────────────────────────────────────

    @property
    def logger(self) -> PluginLogger:
        return self._logger

    # ── Extended Internals (for builtin plugins) ───────

    async def clear_session(self, session_id: str) -> int:
        """Delete all turns for a session. Returns deleted count."""
        if self._memory is None:
            return 0
        if self._guarded_sqlite(self._memory):
            return await self._memory.clear_session(
                session_id, guard=self._admission_check("clear_session")
            )
        return await self._memory.clear_session(session_id)

    async def start_new_session(self, address: ChatAddress) -> str | None:
        """Switch a chat to a new active session through the message router."""
        from nahida_bot.core.router import MessageRouter

        router = self._event_bus.context.app.message_router
        if router is None:
            self._logger.warning(
                "session_new_failed",
                platform=address.channel,
                chat_id=address.target_id,
                reason="router_unavailable",
            )
            return None

        if not address.is_typed:
            self._logger.warning(
                "session_new_failed",
                platform=address.channel,
                chat_id=address.target_id,
                reason="untyped_address",
            )
            return None

        old_id = router.get_active_session_id(address)
        new_id = MessageRouter.make_new_session_id(address)

        def check_switch() -> None:
            if self._native_check is not None:
                self._native_check("start_new_session")
            if router.get_active_session_id(address) != old_id:
                raise PermissionError("Active session changed during switch")

        # Publish the override only when its row exists. A newer /new must
        # not be overwritten by a call that was waiting for the write lock.
        memory = router.memory
        if memory is not None:
            if self._guarded_sqlite(memory):
                await memory.ensure_session(new_id, guard=check_switch)
            else:
                await memory.ensure_session(new_id)
            check_switch()
        router.set_active_session(address, new_id)
        self._logger.debug(
            "session_new_created",
            platform=address.channel,
            chat_id=address.target_id,
            old_session_id=old_id,
            new_session_id=new_id,
        )
        return new_id

    def get_active_session_id(self, address: ChatAddress) -> str:
        """Return the active session id for a typed chat address."""
        router = self._event_bus.context.app.message_router
        if router is None or not address.is_typed:
            return address.chat_key if address.is_typed else address.legacy_key
        return router.get_active_session_id(address)

    def list_commands(self) -> list[CommandInfo]:
        """List registered commands without exposing registry internals."""
        return [entry.to_info() for entry in self._command_registry.all_commands()]

    async def complete_command_argument(
        self, query: CompletionQuery
    ) -> list[CompletionChoice]:
        """Run autocomplete for one command argument.

        Returns an empty list for unknown commands or arguments; completion
        failures never raise (channels answer native autocomplete UIs with
        tight deadlines).
        """
        entry = self._command_registry.get(query.command)
        if entry is None:
            return []
        for argument in entry.arguments:
            if argument.name == query.argument:
                return await run_argument_completion(argument, query)
        return []

    def list_models(self) -> list[dict[str, str]]:
        """List all available provider+model combinations."""
        if self._provider_manager is None:
            return []
        return self._provider_manager.list_available()

    async def set_session_model(self, session_id: str, model_name: str) -> str | None:
        """Switch model for a session. Returns provider id or None."""
        if self._provider_manager is None or self._memory is None:
            self._logger.debug(
                "session_model_set_skipped",
                session_id=session_id,
                requested_model=model_name,
                reason="missing_provider_manager_or_memory",
            )
            return None
        resolved = self._provider_manager.resolve_model_selection(model_name)
        if resolved is None:
            self._logger.debug(
                "session_model_not_found",
                session_id=session_id,
                requested_model=model_name,
            )
            return None
        slot, bare_name = resolved
        metadata = {"provider_id": slot.id, "model": bare_name}
        if self._guarded_sqlite(self._memory):
            await self._memory.update_session_meta(
                session_id,
                metadata,
                ensure=True,
                guard=self._admission_check("set_session_model"),
            )
        else:
            await self._memory.ensure_session(session_id)
            if self._native_check is not None:
                self._native_check("set_session_model")
            await self._memory.update_session_meta(session_id, metadata)
        self._logger.debug(
            "session_model_set",
            session_id=session_id,
            requested_model=model_name,
            provider_id=slot.id,
            stored_model=bare_name,
            default_model=slot.default_model,
        )
        return slot.id

    async def get_session_info(self, session_id: str) -> dict[str, Any]:
        """Get session metadata and turn count.

        Falls back to the default provider slot's model info when
        the session has no explicit model preference stored.
        """
        if self._memory is None:
            return {}
        meta = await self._memory.get_session_meta(session_id)
        result = dict(meta)
        if not result.get("model") and self._provider_manager is not None:
            default_slot = self._provider_manager.default
            if default_slot is not None:
                result.setdefault("provider_id", default_slot.id)
                result.setdefault("model", default_slot.default_model)
        self._logger.debug(
            "session_info_resolved",
            session_id=session_id,
            provider_id=result.get("provider_id", ""),
            model=result.get("model", ""),
            has_explicit_meta=bool(meta),
        )
        return result

    async def update_runtime_settings(
        self, session_id: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        """Merge runtime settings into session metadata and return the result."""
        if self._memory is None:
            self._logger.debug(
                "runtime_settings_update_skipped",
                session_id=session_id,
                reason="missing_memory",
            )
            return {}
        if self._guarded_sqlite(self._memory):
            merged = (
                await self._memory.patch_runtime_settings(
                    session_id,
                    updates,
                    ensure=True,
                    guard=self._admission_check("update_runtime_settings"),
                )
                or {}
            )
        else:
            merged = await self._patch_runtime_settings(session_id, updates)
        self._logger.debug(
            "runtime_settings_updated",
            session_id=session_id,
            keys=sorted(merged.keys()),
        )
        return merged

    async def _patch_runtime_settings(
        self, session_id: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        assert self._memory is not None
        await self._memory.ensure_session(session_id)
        if self._native_check is not None:
            self._native_check("update_runtime_settings")
        patcher = cast(
            Callable[..., Awaitable[dict[str, Any] | None]] | None,
            getattr(self._memory, "patch_runtime_settings", None),
        )
        if callable(patcher):
            return await patcher(session_id, updates) or {}
        meta = await self._memory.get_session_meta(session_id)
        runtime = runtime_meta_from_session_meta(meta)
        merged = merge_runtime_meta(runtime, updates)
        if self._native_check is not None:
            self._native_check("update_runtime_settings")
        await self._memory.update_session_meta(session_id, {RUNTIME_META_KEY: merged})
        return merged

    # ── LLM Access ──────────────────────────────────────

    async def llm_chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str = "",
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:  # Returns LLMResponse from SDK
        """Send a single-turn chat request through the bot's provider system."""
        self._permissions.check_llm_access()

        from nahida_bot_sdk.api import LLMResponse, LLMUsage

        from nahida_bot.agent.context import ContextMessage
        from nahida_bot.agent.providers.base import ToolDefinition

        from nahida_bot.agent.providers.router import (
            ModelRouter,
            resolve_spec_candidates,
            run_routed_chat,
        )

        candidates: list[Any] = []
        slot = None
        resolved_model = ""
        if self._model_router is not None and model:
            candidates = resolve_spec_candidates(self._model_router, model)
            if candidates:
                routed = candidates[0]
                slot = routed.slot
                resolved_model = routed.model or slot.default_model
                self._logger.debug(
                    "llm_chat_model_resolved",
                    spec=model,
                    reason=routed.reason,
                    provider_id=slot.id,
                    model=resolved_model,
                    candidate_count=len(candidates),
                )
        elif self._provider_manager is not None:
            slot = self._provider_manager.default
            if slot is not None:
                resolved_model = slot.default_model
                if isinstance(self._model_router, ModelRouter):
                    candidates = self._model_router.resolve_failover_chain(
                        slot, prefer_healthy_first=True
                    )

        if slot is None:
            raise RuntimeError(
                f"Plugin '{self._plugin_id}': no provider available for "
                f"model spec '{model}'"
            )

        # Convert simple dict messages to ContextMessage list
        ctx_messages: list[ContextMessage] = [
            ContextMessage(
                role=cast(MessageRole, m.get("role", "user")),
                content=m.get("content", ""),
                source=m.get("source", ""),
            )
            for m in messages
        ]

        # Convert tool dicts to ToolDefinition list
        tool_defs: list[ToolDefinition] | None = None
        if tools:
            tool_defs = [
                ToolDefinition(
                    name=t.get("name", ""),
                    description=t.get("description", ""),
                    parameters=t.get("parameters", {}),
                )
                for t in tools
            ]

        if candidates and self._model_router is not None:
            if tool_defs and isinstance(self._model_router, ModelRouter):
                candidates = [
                    route
                    for route in candidates
                    if route.slot.resolve_capabilities(
                        route.effective_model
                    ).tool_calling
                ]

            async def _invoke_candidate(candidate: Any) -> ProviderResponse:
                kwargs: dict[str, Any] = {
                    "messages": ctx_messages,
                    "model": candidate.model or candidate.slot.default_model,
                }
                if tool_defs:
                    kwargs["tools"] = tool_defs
                return await candidate.slot.provider.chat(**kwargs)

            response, used = await run_routed_chat(
                self._model_router,
                candidates,
                _invoke_candidate,
                task=f"plugin:{self._plugin_id}",
            )
            slot = used.slot
            resolved_model = used.model or slot.default_model
        else:
            provider_kwargs: dict[str, Any] = {
                "messages": ctx_messages,
                "model": resolved_model,
            }
            if tool_defs:
                provider_kwargs["tools"] = tool_defs
            response = await slot.provider.chat(**provider_kwargs)

        # Convert ProviderResponse to SDK LLMResponse
        usage = None
        if response.usage is not None:
            usage = LLMUsage(
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                cached_tokens=response.usage.cached_tokens,
                reasoning_tokens=response.usage.reasoning_tokens,
            )

        tool_calls: list[dict[str, Any]] = []
        for tc in response.tool_calls:
            tool_calls.append(
                {
                    "call_id": tc.call_id,
                    "name": tc.name,
                    "arguments": tc.arguments,
                }
            )

        return LLMResponse(
            content=response.content or "",
            model=resolved_model,
            provider=slot.id,
            finish_reason=response.finish_reason or "",
            usage=usage,
            tool_calls=tool_calls,
        )

    async def run_subagent(
        self,
        prompt: str,
        *,
        model: str = "",
        system_prompt: str = "",
        tools: list[str] | None = None,
        max_steps: int = 10,
        timeout_seconds: int = 300,
    ) -> Any:  # Returns SubagentResult from SDK
        """Run a multi-turn subagent with optional tool access."""
        self._permissions.check_llm_access()

        from nahida_bot_sdk.api import SubagentResult

        from nahida_bot.agent.orchestration.models import SubagentSpec
        from nahida_bot.core.context import current_session

        if self._orchestration_service is None:
            raise RuntimeError(
                f"Plugin '{self._plugin_id}': orchestration service is not available"
            )

        session_ctx = current_session.get()
        if session_ctx is None:
            raise RuntimeError(
                f"Plugin '{self._plugin_id}': run_subagent() requires an active "
                f"session context (call it from a command or event handler)"
            )

        # Resolve model spec to provider_id + model
        provider_id = ""
        resolved_model = ""
        if self._model_router is not None and model:
            routed = self._model_router.resolve(model)
            if routed is not None:
                provider_id = routed.slot.id
                resolved_model = routed.model or routed.slot.default_model
                self._logger.debug(
                    "subagent_model_resolved",
                    spec=model,
                    reason=routed.reason,
                    provider_id=provider_id,
                    model=resolved_model,
                )
        elif self._provider_manager is not None:
            default_slot = self._provider_manager.default
            if default_slot is not None:
                provider_id = default_slot.id
                resolved_model = default_slot.default_model

        spec = SubagentSpec(
            task=prompt,
            instructions=system_prompt or None,
            context_mode="isolated",
            provider_id=provider_id or None,
            model=resolved_model or None,
            timeout_seconds=timeout_seconds,
            tool_allowlist=tuple(tools or []),
            notify_policy="silent",
        )

        task = await self._orchestration_service.spawn_subagent(spec)
        completed = await self._orchestration_service.wait_for_task(
            task.task_id, timeout_seconds=timeout_seconds
        )

        if completed is None:
            return SubagentResult(
                final_response="",
                status="timed_out",
                model=resolved_model,
                provider=provider_id,
                error="Subagent timed out.",
            )

        return SubagentResult(
            final_response=completed.summary or "",
            status=completed.status.value,
            model=resolved_model,
            provider=provider_id,
            error=completed.error or "",
        )

    def get_provider_manager(self) -> Any:
        """Access the ProviderManager (if configured)."""
        return self._provider_manager

    def get_current_attachments(self) -> tuple[InboundAttachment, ...]:
        """Expose only the attachments bound to the in-flight agent turn."""
        from nahida_bot.core.context import current_attachments, current_session

        return current_attachments.get() if current_session.get() is not None else ()

    async def resolve_current_attachment(self, index: int) -> MediaDownloadResult:
        """Resolve a trusted inbound reference through its originating channel."""
        from pathlib import Path

        from nahida_bot.core.context import current_session

        self._permissions.check_filesystem_read("temp")
        context = current_session.get()
        attachments = self.get_current_attachments()
        if context is None or not 0 <= index < len(attachments):
            raise ValueError("Attachment index is outside the current turn")
        attachment = attachments[index]
        if attachment.path and Path(attachment.path).is_file():
            return MediaDownloadResult(
                path=attachment.path,
                file_name=Path(attachment.path).name,
                mime_type=attachment.mime_type,
                file_size=attachment.file_size,
            )
        channel = (
            self._channel_registry.get(context.platform)
            if self._channel_registry is not None
            else None
        )
        if channel is None or not attachment.platform_id:
            raise ValueError("This attachment has no downloadable media reference")
        result = await channel.download_media(attachment.platform_id)
        if result is None or not Path(result.path).is_file():
            raise ValueError("The channel could not download this attachment")
        return result

    def get_media_store(self) -> MediaStore | None:
        """Access the shared MediaStore (if configured).

        Channel plugins use this so eager media downloads flow through the
        same key locks, TTL, and cleanup as the agent resolver.
        """
        app = self._event_bus.context.app
        return getattr(app, "media_store", None)

    def get_multimodal_image_fallback_model(self) -> str:
        """Return the configured image fallback model spec.

        Desktop screenshot understanding shares this route with ordinary
        inbound image handling, so a non-visual main model behaves consistently
        across both flows.
        """
        app = self._event_bus.context.app
        settings = getattr(app, "settings", None)
        multimodal = getattr(settings, "multimodal", None)
        return str(getattr(multimodal, "image_fallback_model", "") or "")

    async def query_provider_quota(
        self,
        provider_id: str = "",
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Return provider-owned quota reports for commands and plugins."""
        if self._provider_manager is None:
            return []
        reports = await self._provider_manager.query_quotas(
            provider_id,
            force_refresh=force_refresh,
        )
        return [report.to_dict() for report in reports]

    def get_model_router(self) -> Any:
        """Access the unified ModelRouter (if configured)."""
        return self._model_router

    @property
    def speech_service(self) -> Any | None:
        """Access the shared SpeechService (if configured via webapi.speech)."""
        return self._speech_service

    @property
    def orchestration_service(self) -> Any | None:
        """Access the AgentOrchestrator exposed to built-in tools."""
        return self._orchestration_service

    @property
    def message_router(self) -> Any | None:
        """Access the MessageRouter for /stop command support."""
        return self._event_bus.context.app.message_router

    @property
    def desktop_announcement_service(self) -> Any | None:
        """Access the restricted Desktop announcement service."""
        return getattr(
            self._event_bus.context.app, "desktop_announcement_service", None
        )

    @property
    def desktop_control_service(self) -> Any | None:
        """Access the actor-bound Desktop control service."""
        return getattr(self._event_bus.context.app, "desktop_control_service", None)

    def get_session_run_status(self, session_id: str) -> dict[str, Any]:
        """Return the current agent run status for a session."""
        router = self.message_router
        if router is None:
            return {"active": False, "state": "idle", "pending_messages": 0}
        return router.get_session_run_status(session_id)

    # ── Registration Lifecycle ─────────────────────────

    def add_decorated_registrations(self, plugin: Any) -> None:
        """Remember class-level decorator registrations for this plugin instance."""
        if self._decorated_registrations_added:
            return
        bind_decorated_registrations(plugin, self)
        self._decorated_registrations_added = True

    def activate_registrations(self) -> None:
        """Activate all remembered registrations for an enabled plugin."""
        self._generation += 1
        self._registrations_active = True
        if self._service_registry is not None:
            for entry in self._registered_services.values():
                self._service_registry.register(entry)
        for name in self._registered_commands:
            self._activate_command(name)
        for name in self._registered_tools:
            self._activate_tool(name)
        for registration in self._event_registrations:
            self._activate_event_registration(registration)
        for channel_id in self._registered_channels:
            self._activate_channel(channel_id)
        for registration in self._webhook_registrations:
            self._activate_webhook_registration(registration)
        for type_key in self._registered_provider_types:
            self._activate_provider_type(type_key)
        for global_key in self._registered_supplements:
            self._activate_supplement(global_key)
        for global_key in self._registered_status_providers:
            self._activate_status_provider(global_key)
        for surface_id in self._registered_desktop_surface_providers:
            self._activate_desktop_surface_provider(surface_id)

    def deactivate_registrations(self) -> None:
        """Deactivate all active registrations without forgetting them."""
        for task in tuple(self._background):
            if task is not asyncio.current_task():
                task.cancel()
        if self._service_registry is not None:
            self._service_registry.unregister_owner(self._plugin_id)
        for name in list(self._active_commands):
            self._command_registry.unregister(name)
            self._active_commands.discard(name)
        for name in list(self._active_tools):
            self._tool_registry.unregister(name)
            self._active_tools.discard(name)
        self._deactivate_event_registrations(clear=False)
        for channel_id in list(self._active_channels):
            if self._channel_registry is not None:
                self._channel_registry.unregister(channel_id)
            self._active_channels.discard(channel_id)
        self._deactivate_webhook_registrations(clear=False)

        from nahida_bot.agent.providers.registry import unregister_runtime_provider

        for type_key in list(self._active_provider_types):
            unregister_runtime_provider(type_key, owner_plugin_id=self._plugin_id)
            self._active_provider_types.discard(type_key)
        for global_key in list(self._active_supplements):
            if self._supplement_registry is not None:
                self._supplement_registry.unregister(global_key)
            self._active_supplements.discard(global_key)
        for global_key in list(self._active_status_providers):
            if self._status_provider_registry is not None:
                self._status_provider_registry.unregister(global_key)
            self._active_status_providers.discard(global_key)
        for surface_id in list(self._active_desktop_surface_providers):
            if self._desktop_surface_registry is not None:
                self._desktop_surface_registry.unregister(self._plugin_id, surface_id)
            self._active_desktop_surface_providers.discard(surface_id)
        self._registrations_active = False

    def clear_registrations(self) -> None:
        """Permanently clear all registrations owned by this plugin."""
        self.deactivate_registrations()
        self._registered_commands.clear()
        self._registered_command_names.clear()
        self._registered_tools.clear()
        self._event_registrations.clear()
        self._registered_channels.clear()
        self._webhook_registrations.clear()
        self._registered_provider_types.clear()
        self._registered_supplements.clear()
        self._registered_status_providers.clear()
        self._registered_services.clear()
        self._registered_desktop_surface_providers.clear()
        self._page_handlers.clear()
        self._decorated_registrations_added = False

    def _activate_command(self, name: str) -> None:
        if name in self._active_commands:
            return
        self._command_registry.register(self._registered_commands[name])
        self._active_commands.add(name)

    def _activate_tool(self, name: str) -> None:
        if name in self._active_tools:
            return
        self._tool_registry.register(self._registered_tools[name])
        self._active_tools.add(name)

    def _activate_event_registration(self, registration: _EventRegistration) -> None:
        if registration.active:
            return

        async def _adapted(event: Any, ctx: Any) -> None:
            await registration.handler(event)

        subscription = self._event_bus.subscribe(
            registration.event_type,
            _adapted,
            priority=100,
            timeout=30.0,
        )
        registration.adapted_handler = _adapted
        registration.subscription = subscription
        registration.active = True
        self._handler_registry.register(
            HandlerEntry(
                event_type=registration.event_type,
                handler=_adapted,
                plugin_id=self._plugin_id,
            )
        )

    def _activate_channel(self, channel_id: str) -> None:
        if channel_id in self._active_channels:
            return
        if self._channel_registry is None:
            raise RuntimeError("Channel registry is not available")
        self._channel_registry.register(self._registered_channels[channel_id])
        self._active_channels.add(channel_id)

    def _activate_webhook_registration(
        self, registration: _WebhookRegistration
    ) -> None:
        if registration.active:
            return
        if self._webhost_service is None:
            raise RuntimeError("WebHost service is not available")
        registration.service_handle = self._webhost_service.register(
            plugin_id=self._plugin_id,
            path=registration.path,
            handler=registration.handler,
            methods=registration.methods,
        )
        registration.active = True

    def _activate_provider_type(self, type_key: str) -> None:
        if type_key in self._active_provider_types:
            return
        from nahida_bot.agent.providers.registry import register_runtime_provider

        factory, config_schema, description = self._registered_provider_types[type_key]
        register_runtime_provider(
            type_key,
            factory,
            description=description,
            config_schema=config_schema,
            owner_plugin_id=self._plugin_id,
        )
        self._active_provider_types.add(type_key)

    def _activate_desktop_surface_provider(self, surface_id: str) -> None:
        if surface_id in self._active_desktop_surface_providers:
            return
        if self._desktop_surface_registry is None:
            raise RuntimeError("Desktop surface registry is not available")
        self._desktop_surface_registry.register(
            self._registered_desktop_surface_providers[surface_id]
        )
        self._active_desktop_surface_providers.add(surface_id)

    def _remove_event_registration(self, registration: _EventRegistration) -> None:
        if registration.active:
            if registration.subscription is not None:
                registration.subscription.unsubscribe()
            if registration.adapted_handler is not None:
                self._handler_registry.unregister(
                    registration.adapted_handler,
                    self._plugin_id,
                )
            registration.subscription = None
            registration.adapted_handler = None
            registration.active = False
        if registration in self._event_registrations:
            self._event_registrations.remove(registration)

    def _remove_webhook_registration(self, registration: _WebhookRegistration) -> None:
        if registration.active and registration.service_handle is not None:
            registration.service_handle.unsubscribe()
        registration.service_handle = None
        registration.active = False
        if registration in self._webhook_registrations:
            self._webhook_registrations.remove(registration)

    def _deactivate_event_registrations(self, *, clear: bool) -> None:
        for registration in list(self._event_registrations):
            if registration.subscription is not None:
                registration.subscription.unsubscribe()
            registration.subscription = None
            registration.adapted_handler = None
            registration.active = False
        self._handler_registry.unregister_by_plugin(self._plugin_id)
        if clear:
            self._event_registrations.clear()

    def _deactivate_webhook_registrations(self, *, clear: bool) -> None:
        for registration in list(self._webhook_registrations):
            if registration.service_handle is not None:
                registration.service_handle.unsubscribe()
            registration.service_handle = None
            registration.active = False
        if clear:
            self._webhook_registrations.clear()

    # ── Cleanup ────────────────────────────────────────

    def clear_subscriptions(self) -> None:
        """Unsubscribe all event handlers registered by this plugin."""
        self._deactivate_event_registrations(clear=True)

    def set_runtime_services(
        self,
        *,
        workspace_manager: WorkspaceManager
        | None
        | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        memory_store: SQLiteMemoryStore
        | None
        | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        message_delivery_store: SQLiteMessageDeliveryStore
        | None
        | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        provider_manager: Any | None | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        model_router: Any | None | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        scheduler_service: Any | None | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        orchestration_service: Any | None | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        plugin_data_repo: SQLitePluginDataRepository
        | None
        | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        plugin_secret_repo: SQLitePluginSecretRepository
        | None
        | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        webhost_service: Any | None | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        task_manager: Any | None | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        document_store_manager: Any
        | None
        | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        chat_metadata_store: Any | None | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        temp_file_service: ManagedTempFileService
        | None
        | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
        speech_service: Any | None | RuntimeServiceUnset = RUNTIME_SERVICE_UNSET,
    ) -> None:
        """Update runtime services after early plugin loading.

        An omitted argument preserves the current service.  Passing ``None``
        explicitly clears it so staged initialization can update one service
        without accidentally resetting the others.
        """
        if not isinstance(workspace_manager, RuntimeServiceUnset):
            self._workspace = workspace_manager
        if not isinstance(memory_store, RuntimeServiceUnset):
            # The lazily-built MemoryService wraps ``_memory``; a store swap
            # must invalidate that wrapper.
            self._memory = memory_store
            self._memory_service_cache = None
        if not isinstance(message_delivery_store, RuntimeServiceUnset):
            self._message_delivery_store = message_delivery_store
        if not isinstance(provider_manager, RuntimeServiceUnset):
            self._provider_manager = provider_manager
        if not isinstance(model_router, RuntimeServiceUnset):
            self._model_router = model_router
        if not isinstance(scheduler_service, RuntimeServiceUnset):
            self._scheduler_service = scheduler_service
        if not isinstance(orchestration_service, RuntimeServiceUnset):
            self._orchestration_service = orchestration_service
        if not isinstance(chat_metadata_store, RuntimeServiceUnset):
            self._chat_metadata_store = chat_metadata_store
        if not isinstance(webhost_service, RuntimeServiceUnset):
            self._webhost_service = webhost_service
        if not isinstance(plugin_data_repo, RuntimeServiceUnset):
            self._plugin_data_repo = plugin_data_repo
        if not isinstance(plugin_secret_repo, RuntimeServiceUnset):
            self._plugin_secret_repo = plugin_secret_repo
        if not isinstance(task_manager, RuntimeServiceUnset):
            self._task_manager = task_manager
        if not isinstance(document_store_manager, RuntimeServiceUnset):
            self._document_store_manager = document_store_manager
        if not isinstance(temp_file_service, RuntimeServiceUnset):
            self._temp_file_service = temp_file_service
        if not isinstance(speech_service, RuntimeServiceUnset):
            self._speech_service = speech_service

    # ── Document Store ────────────────────────────────────

    def get_document_store_manager(self) -> Any:
        """Return the ``DocumentStoreManager`` for creating/accessing document collections."""
        self._permissions.check_llm_access()
        return self._document_store_manager

    # ── Task Management ──────────────────────────────

    def create_background_task(
        self, coro: Coroutine[Any, Any, Any], *, name: str | None = None
    ) -> asyncio.Task[Any]:
        generation = self._generation

        def check() -> None:
            if not self._registrations_active or generation != self._generation:
                raise PermissionError("Plugin registration expired")

        task = self._start_background(coro, name, check)
        self._background.add(task)
        task.add_done_callback(self._background.discard, context=contextvars.Context())
        return task

    async def drain_background(self, timeout: float) -> bool:
        running = {t for t in self._background if not t.done()}
        if not running:
            return True
        _, pending = await asyncio.wait(running, timeout=timeout)
        return not pending

    def _start_background(
        self,
        coro: Coroutine[Any, Any, Any],
        name: str | None,
        check: Callable[[], None],
        ready: asyncio.Event | None = None,
    ) -> asyncio.Task[Any]:
        """Keep return values and close an unstarted coroutine exactly once."""
        started = False

        async def run() -> Any:
            nonlocal started
            if ready is not None:
                await ready.wait()
            check()
            manager = self._task_manager
            async with (
                manager.plugin_admission(self._plugin_id, name or "sdk", check)
                if manager is not None
                else nullcontext()
            ):
                started = True
                return await coro

        def cleanup(done: asyncio.Task[Any]) -> None:
            if not started:
                coro.close()
            if not done.cancelled() and (exc := done.exception()) is not None:
                if not self._registrations_active and isinstance(exc, PermissionError):
                    return
                self._logger.warning(
                    "plugin.background_task_failed",
                    plugin_id=self._plugin_id,
                    generation=self._generation,
                    error_type=type(exc).__name__,
                )

        wrapper = run()
        try:
            check()
            task = asyncio.create_task(wrapper, name=name, context=background_context())
        except BaseException:
            wrapper.close()
            coro.close()
            raise
        task.add_done_callback(cleanup, context=contextvars.Context())
        return task

    def spawn_task(
        self,
        name: str,
        coro: Coroutine[Any, Any, Any],
        *,
        kind: str = "oneshot",
    ) -> None:
        """Spawn a named background task owned by this plugin."""
        if self._task_manager is None:
            coro.close()
            raise RuntimeError("TaskManager is not available")
        if self._generation and not self._registrations_active:
            coro.close()
            raise PermissionError("Plugin registration expired")
        check = self._admission_check("spawn_task")
        if check is None:
            background_context().run(
                self._task_manager.spawn,
                name=name,
                coro=coro,
                owner=self._plugin_id,
                kind=kind,
            )
            return
        background_context().run(
            self._task_manager.spawn,
            name=name,
            coro=coro,
            owner=self._plugin_id,
            kind=kind,
            admission_check=check,
        )

    def cancel_task(self, name: str) -> bool:
        """Cancel a task by name within this plugin's scope."""
        if self._task_manager is None:
            return False
        return self._task_manager.cancel(f"{self._plugin_id}:{name}")

    def spawn_interval_task(
        self,
        name: str,
        func: Callable[[], Awaitable[None]],
        *,
        interval_seconds: float,
        initial_delay: float = 0.0,
    ) -> None:
        """Spawn a periodic task owned by this plugin."""
        if self._task_manager is None:
            raise RuntimeError("TaskManager is not available")
        if self._generation and not self._registrations_active:
            raise PermissionError("Plugin registration expired")
        check = self._admission_check("spawn_interval_task")
        if check is None:
            background_context().run(
                self._task_manager.spawn_interval,
                name=name,
                func=func,
                owner=self._plugin_id,
                interval_seconds=interval_seconds,
                initial_delay=initial_delay,
            )
            return
        background_context().run(
            self._task_manager.spawn_interval,
            name=name,
            func=func,
            owner=self._plugin_id,
            admission_check=check,
            interval_seconds=interval_seconds,
            initial_delay=initial_delay,
        )
