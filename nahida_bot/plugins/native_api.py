"""M5 adapter for the existing BotAPI protocol in a trusted interpreter.

The actual services stay in RealBotAPI. A plugin gets a generation-bound
facade, never the registries, engine, event bus or unrestricted service graph.
"""

from __future__ import annotations

import asyncio
import inspect
from collections import deque
from collections.abc import Callable, Coroutine, Sequence
from functools import wraps
from typing import Any

from nahida_bot_sdk.api import BotAPI
from nahida_bot_sdk.events import (
    AgentStopRequested,
    MessageObserved,
    MessageReactionEvent,
    MessageReceived,
    PokeEvent,
)

from nahida_bot.core.context import current_session
from nahida_bot.core.performance.events import background_context
from nahida_bot.plugins.api_bridge import RealBotAPI
from nahida_bot.plugins.catalog_routes import CatalogRoutes
from nahida_bot.plugins.manifest import PluginManifest
from nahida_bot.plugins.plugin_calls import (
    PluginCalls,
    bound_operation,
    current_plugin_call,
)

SDK_MEMBERS = frozenset(name for name in vars(BotAPI) if not name.startswith("_"))
_REGISTRATION = frozenset(
    name for name in SDK_MEMBERS if name.startswith(("register_", "unregister_"))
) | {"subscribe"}
_STARTUP_READS = {
    "get_media_store",
    "plugin_data_list",
    "plugin_data_get",
    "plugin_secret_get",
    "get_workspace_root",
    "workspace_read",
    "resolve_workspace_path",
    "get_multimodal_image_fallback_model",
    "list_models",
    "get_document_store_manager",
    "get_model_router",
    "get_provider_manager",
    "list_commands",
    "get_current_attachments",
    "get_workspace_binding",
    "actor_account_key",
    "get_session_info",
    "get_session_run_status",
    "get_active_session_id",
    "get_chat_names",
}


def capabilities(manifest: PluginManifest, extensions: frozenset[str]) -> list[str]:
    """Freeze the declared ceiling before handing a separate manifest to the plugin."""
    allowed = set(SDK_MEMBERS | extensions)
    p = manifest.permissions
    for enabled, names in (
        (p.plugin_data.read, "plugin_data_get plugin_data_list"),
        (p.plugin_data.write, "plugin_data_set plugin_data_delete"),
        (p.plugin_data.read and p.plugin_data.write, "plugin_data_compare_and_set"),
        (p.plugin_secrets.read, "plugin_secret_get"),
        (p.plugin_secrets.write, "plugin_secret_set plugin_secret_delete"),
        (
            p.memory.read,
            "memory_browse memory_get memory_context memory_search memory_list_items read_chat_history",
        ),
        (p.memory.write, "identity_claim memory_store memory_update memory_archive"),
        (
            "message_router" in extensions,
            "clear_session start_new_session set_session_model update_runtime_settings identity_manage record_session_event record_message_delivery query_provider_quota search_chat_history search_chats get_chat_names recall_cross_chat",
        ),
        (p.memory.read or "message_router" in extensions, "get_session_info"),
        (
            p.memory.read and "MessageObserved" in manifest.capabilities.subscribes_to,
            "observe_session_status",
        ),
        (p.network.inbound or "message_router" in extensions, "get_media_store"),
        (p.network.inbound, "register_channel register_webhook_endpoint"),
        (bool(p.network.outbound), "send_message"),
        (p.llm_access, "llm_chat run_subagent"),
        (
            p.llm_access and "get_document_store_manager" in extensions,
            "get_document_store_manager",
        ),
        ("workspace" in p.filesystem.read, "workspace_read resolve_workspace_path"),
        ("workspace" in p.filesystem.write, "workspace_write"),
        ("temp" in p.filesystem.read, "resolve_current_attachment"),
        (
            "AgentResponseRequested" in manifest.capabilities.emits,
            "request_agent_response",
        ),
        (p.system.subprocess, "exec_runner"),
    ):
        if not enabled:
            allowed.difference_update(names.split())
    return sorted(allowed)


class _Subscription:
    def __init__(self, api: NativeBotAPI, handle: Any) -> None:
        self._api = api
        self._handle = handle
        self._closed = False

    def unsubscribe(self) -> None:
        if self._closed or self._api._calls.retired:
            return
        self._api._calls.check("subscribe")
        self._api._routes.change(self._handle.unsubscribe)
        self._closed = True


class _BoundResource:
    """Bounded SDK operations for the media cache and shared speech provider."""

    def __init__(self, value: Any, names: set[str], check: Callable[[], None]) -> None:
        self._value = value
        self._names = names
        self._check = check

    def __getattr__(self, name: str) -> Any:
        if name not in self._names:
            raise AttributeError(name)
        self._check()
        value = getattr(self._value, name)
        if not callable(value):
            return value
        if inspect.iscoroutinefunction(value):

            @bound_operation
            async def run(*args: Any, **kwargs: Any) -> Any:
                self._check()
                result = await value(*args, **kwargs)
                self._check()
                return result

            return run

        def sync(*args: Any, **kwargs: Any) -> Any:
            self._check()
            return value(*args, **kwargs)

        return sync

    async def close(self) -> None:
        # The host, not one plugin generation, owns a shared service.
        return None


class NativeBotAPI:
    """Instance-local SDK backend. Bound methods also recheck on invocation."""

    def __init__(
        self, bridge: RealBotAPI, calls: PluginCalls, extensions: frozenset[str]
    ) -> None:
        self._host = bridge
        self._calls = calls
        self._host._native_check = calls.check
        self._routes = CatalogRoutes(bridge, calls)
        self._extensions = extensions
        self._ready = asyncio.Event()
        self._deferred: deque[Callable[[], None]] = deque()
        self._waiting: dict[
            str, tuple[Callable[[], None], Coroutine[Any, Any, Any] | None]
        ] = {}

    @staticmethod
    def extensions(plugin_id: str, bundled: bool) -> frozenset[str]:
        if not bundled:
            return frozenset()
        if plugin_id in ("daily-brief", "notification-router"):
            return frozenset({"scheduled_actor"})
        if plugin_id == "conversation_joiner":
            return frozenset({"observe_session_status"})
        if plugin_id in ("builtin-commands", "knowledge_base", "nahida.pomodoro"):
            from nahida_bot.plugins.m5_ports import PORTS

            if plugin_id == "builtin-commands":
                return PORTS - {"get_document_store_manager"}
            if plugin_id == "knowledge_base":
                return frozenset({"get_model_router", "get_document_store_manager"})
            return frozenset({"desktop_control_service"})
        if plugin_id == "tts":
            return frozenset({"speech_service"})
        if plugin_id in ("image_generation", "image-generation"):
            return frozenset({"resolve_image_token"})
        return frozenset()

    @property
    def catalog_version(self) -> int:
        self._calls.check("register_tool")
        return self._calls.catalog.core.version

    @property
    def actor_account_key(self) -> str:
        self._calls.check("actor_account_key")
        frame = current_plugin_call.get()
        if frame:
            return frame.actor
        return self._host.actor_account_key

    @property
    def logger(self) -> Any:
        return self._host.logger

    def get_current_attachments(self) -> tuple[Any, ...]:
        self._calls.check("get_current_attachments")
        frame = current_plugin_call.get()
        return frame.attachments if frame else self._host.get_current_attachments()

    async def dispatch_page_action(
        self, page_id: str, action: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._host.dispatch_page_action(page_id, action, payload)

    def _commit(self, instance: Any) -> None:
        if self._calls.lease.owner == "knowledge_base":
            self._routes.kb_instance = instance
        self._routes.publish()
        # No await between catalog publication, task creation and opening
        # the barrier. A loop failure rolls back before a consumer can run.
        # Transfer ownership one item at a time. Rollback must only close
        # coroutines which have not been handed to TaskManager.
        for name in tuple(self._waiting):
            start, _ = self._waiting.pop(name)
            start()
        while self._deferred:
            background_context().run(self._deferred.popleft())
        self._ready.set()

    def _retire(self) -> None:
        if self._calls.retired:
            return
        self._routes.retire()
        self._deferred.clear()
        for _, coro in self._waiting.values():
            if coro is not None:
                coro.close()
        self._waiting.clear()

    def defer_until_active(self, factory: Callable[[], None]) -> None:
        self._calls.check("spawn_task")
        if self._calls.preparing:
            self._deferred.append(factory)
        else:
            background_context().run(factory)

    def create_background_task(
        self, coro: Coroutine[Any, Any, Any], *, name: str | None = None
    ) -> asyncio.Task[Any]:
        """Separate owner work from the triggering credentials and deadline."""
        task = self._host._start_background(
            coro, name, lambda: self._calls.check("spawn_task"), self._ready
        )
        self._calls.track(task)
        return task

    def _task(
        self,
        name: str,
        start: Callable[[], None],
        coro: Coroutine[Any, Any, Any] | None,
    ) -> None:
        def isolated() -> None:
            background_context().run(start)

        if self._calls.preparing:
            if name in self._waiting:
                if coro is not None:
                    coro.close()
                raise ValueError("Duplicate plugin background task")
            self._waiting[name] = (isolated, coro)
        else:
            isolated()

    def spawn_task(
        self, name: str, coro: Coroutine[Any, Any, Any], *, kind: str = "oneshot"
    ) -> None:
        try:
            self._calls.check("spawn_task")
        except BaseException:
            coro.close()
            raise
        # The host accepts ownership even if TaskManager rejects the name.
        self._task(name, lambda: self._host.spawn_task(name, coro, kind=kind), coro)

    def spawn_interval_task(
        self,
        name: str,
        func: Callable[[], Any],
        *,
        interval_seconds: float,
        initial_delay: float = 0.0,
    ) -> None:
        self._calls.check("spawn_interval_task")
        self._task(
            name,
            lambda: self._host.spawn_interval_task(
                name,
                func,
                interval_seconds=interval_seconds,
                initial_delay=initial_delay,
            ),
            None,
        )

    def cancel_task(self, name: str) -> bool:
        if self._calls.retired:
            return False
        self._calls.check("cancel_task")
        if self._calls.preparing:
            staged = self._waiting.pop(name, None)
            if staged and staged[1] is not None:
                staged[1].close()
            return staged is not None
        return self._host.cancel_task(name)

    def on_event(self, event_type: type) -> Callable[..., Any]:
        def decorate(handler: Callable[..., Any]) -> Callable[..., Any]:
            self.subscribe(event_type, handler)
            return handler

        return decorate

    @bound_operation
    async def publish_event(self, event: Any) -> None:
        """Channel facts belong to the active registered channel, never a Node credential."""
        self._require("publish_event")
        if isinstance(
            event, (MessageObserved, MessageReceived, PokeEvent, MessageReactionEvent)
        ):
            if isinstance(event, (MessageReceived, MessageObserved)):
                payload = event.payload
                channel = payload.message.platform
                if (
                    payload.credential_id
                    or payload.actor_account_key
                    or payload.transport_address
                    or payload.reply_route
                ):
                    raise PermissionError("A channel cannot assert a device identity")
            else:
                channel = event.payload.chat_address.channel
            owner = self._calls.catalog.core.lookup("channel", channel)
            if (
                not owner
                or owner[:2] != (self._calls.lease.owner, self._calls.lease.generation)
                or event.source != channel
            ):
                raise PermissionError("Channel facts require its active generation")
        elif isinstance(event, AgentStopRequested):
            session = current_session.get()
            if (
                "message_router" not in self._extensions
                or session is None
                or session.session_id != event.payload.session_id
            ):
                raise PermissionError("Unbound session stop")
        else:
            # Host lifecycle, delivery and run receipts cannot be manufactured
            # using a plugin's general event emission capability.
            if type(event).__module__ == "nahida_bot_sdk.events":
                raise PermissionError("Use the dedicated SDK operation for host events")
            self._host._permissions.check_event_emit(type(event).__name__)
        await self._host.publish_event(event)
        self._require("publish_event")

    def _register(
        self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        if self._calls.retired and name.startswith("unregister_"):
            return False
        self._calls.check(name)
        target = self._routes.declared
        if name == "subscribe":
            event_type = args[0] if args else kwargs["event_type"]
            allowed = self._host._manifest.capabilities.subscribes_to
            if not isinstance(event_type, type) or (
                allowed and event_type.__name__ not in allowed
            ):
                raise PermissionError("Event outside declared subscription scope")

        def apply() -> Any:
            if name == "register_tool" and not self._calls.preparing:
                key = args[0] if args else kwargs["name"]
                target.unregister_tool(key)
            return getattr(target, name)(*args, **kwargs)

        result = self._routes.change(apply)
        if name in ("subscribe", "register_webhook_endpoint"):
            return _Subscription(self, result)
        return result

    @bound_operation
    async def update_tools(
        self,
        expected_version: int,
        remove: Sequence[str],
        add: Sequence[tuple[str, str, dict[str, Any], Callable[..., Any]]],
    ) -> int:
        """Atomically acknowledge a versioned MCP remove/add batch."""
        self._calls.check("register_tool")
        self._calls.check("unregister_tool")
        target = self._routes.declared

        def change() -> None:
            for name in remove:
                if not target.unregister_tool(name):
                    raise KeyError("Unknown tool in catalog update")
            for entry in add:
                target.register_tool(*entry)

        self._routes.change(change, expected=expected_version)
        return self.catalog_version

    def get_media_store(self) -> Any:
        def check() -> None:
            self._calls.check("get_media_store")

        check()
        media = self._host.get_media_store()
        if media is None:
            return None
        return _BoundResource(
            media, {"get_entry", "get_or_create", "invalidate", "ttl_seconds"}, check
        )

    @bound_operation
    async def call_plugin_service(
        self,
        service: str,
        operation: str,
        arguments: dict[str, Any],
        *,
        actor_account_key: str = "",
    ) -> dict[str, Any]:
        self._require("call_plugin_service")
        actor = self.actor_account_key
        if actor_account_key and actor != actor_account_key:
            if (
                actor
                or "scheduled_actor" not in self._extensions
                or current_plugin_call.get() is not None
                or current_session.get() is not None
            ):
                raise PermissionError("Cannot change an authenticated actor")
            from nahida_bot.plugins.scheduled_services import check_scheduled_service

            self._calls.check("scheduled_actor")
            arguments = dict(arguments)
            await check_scheduled_service(
                self.plugin_data_get,
                self._calls.lease.owner,
                self._host._manifest.config,
                actor_account_key,
                service,
                operation,
                arguments,
            )
            self._require("call_plugin_service")
        with self._calls.service_scope():
            result = await self._host.call_plugin_service(
                service,
                operation,
                arguments,
                actor_account_key=actor or actor_account_key,
            )
        self._require("call_plugin_service")
        return result

    def _require(self, name: str) -> None:
        self._calls.check(name)
        if self._calls.preparing and name not in _STARTUP_READS:
            raise PermissionError("Plugin not published")

    def _port(self, name: str) -> Any:
        def check() -> None:
            self._calls.check(name)

        if name == "speech_service":
            check()
            value = self._host.speech_service
            return (
                _BoundResource(value, {"supported_provider_types", "synthesize"}, check)
                if value
                else None
            )
        if name == "resolve_image_token":

            @bound_operation
            async def token(provider_id: str) -> Any:
                self._require(name)
                from nahida_bot.plugins.image_generation.plugin import (
                    resolve_codex_token,
                )

                result = await resolve_codex_token(
                    self._host.get_provider_manager(), provider_id
                )
                self._require(name)
                return result

            return token
        from nahida_bot.plugins.m5_ports import resolve_port

        return resolve_port(self._host, name, check)

    def __getattr__(self, name: str) -> Any:
        if (
            name in ("scheduled_actor", "observe_session_status")
            or name not in self._extensions
        ):
            raise AttributeError(name)
        return self._port(name)

    def _member(self, name: str) -> Any:
        if name in self._extensions:
            return self._port(name)
        if name in ("scheduler_service", "get_document_store_manager"):
            # Only the host's explicitly trusted command and KB packages get
            # these transitional ports. No live service is passed through.
            if name == "scheduler_service":
                self._calls.check(name)
                return None

            def unavailable() -> None:
                self._calls.check(name)
                return None

            return unavailable
        if name in _REGISTRATION:

            def register(*args: Any, **kwargs: Any) -> Any:
                return self._register(name, args, kwargs)

            return register
        target = getattr(self._host, name)
        if inspect.iscoroutinefunction(target):

            async def invoke(*args: Any, **kwargs: Any) -> Any:
                self._require(name)
                if name in (
                    "clear_session",
                    "set_session_model",
                    "update_runtime_settings",
                    "get_session_info",
                    "start_new_session",
                ):
                    session = current_session.get()
                    target_id = (
                        args[0]
                        if args
                        else kwargs.get(
                            "address" if name == "start_new_session" else "session_id"
                        )
                    )
                    if session is None or (
                        target_id
                        != (
                            session.chat_address
                            if name == "start_new_session"
                            else session.session_id
                        )
                    ):
                        raise PermissionError("Caller does not own this session")
                result = await target(*args, **kwargs)
                self._require(name)
                return result

            return invoke

        def read(*args: Any, **kwargs: Any) -> Any:
            self._require(name)
            if name in ("get_active_session_id", "get_session_run_status"):
                self._check_session_read(name, args, kwargs)
            return target(*args, **kwargs)

        return read

    def _check_session_read(
        self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> None:
        session = current_session.get()
        # The bundled observer coalesces messages on its own timer. After
        # /new it must resolve the active session before reading run status.
        if session is None and "observe_session_status" in self._extensions:
            self._calls.check("observe_session_status")
        elif name == "get_active_session_id":
            address = args[0] if args else kwargs.get("address")
            if session is None or address is None or address != session.chat_address:
                raise PermissionError("Caller does not own this chat")
        else:
            target = args[0] if args else kwargs.get("session_id")
            if session is None or target != session.session_id:
                raise PermissionError("Caller does not own this session")
        if name == "get_session_run_status" and self._host.message_router is None:
            raise RuntimeError("Session state unavailable")


def _sdk_member(name: str, spec: Any) -> Any:
    """Use real class members for runtime_checkable Protocol on CPython 3.12+."""
    if isinstance(spec, property):
        return property(lambda api: api._member(name))
    if inspect.iscoroutinefunction(spec):

        @bound_operation
        @wraps(spec)
        async def invoke(api: NativeBotAPI, *args: Any, **kwargs: Any) -> Any:
            return await api._member(name)(*args, **kwargs)

        return invoke

    @wraps(spec)
    def call(api: NativeBotAPI, *args: Any, **kwargs: Any) -> Any:
        return api._member(name)(*args, **kwargs)

    return call


for _name in SDK_MEMBERS:
    if _name not in vars(NativeBotAPI):
        setattr(NativeBotAPI, _name, _sdk_member(_name, vars(BotAPI)[_name]))
