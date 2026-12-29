"""Turn staged SDK declarations into one Rust publication per plugin.

Only the application loop mutates the table. The event bus, web host and
provider factories retain Python trampolines, never unguarded plugin handlers.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Iterator
from copy import copy, deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from nahida_bot.plugins.api_bridge import (
    RealBotAPI,
    _EventRegistration,
    _WebhookRegistration,
)
from nahida_bot.plugins.catalog import Route, fingerprint
from nahida_bot.plugins.plugin_calls import PluginCalls

# These containers hold *desired* registrations. An inactive bridge validates
# them with the same SDK rules as v2 without publishing on a Python registry.
_CONTAINERS = (
    "_registered_tools",
    "_registered_commands",
    "_registered_command_names",
    "_registered_channels",
    "_registered_provider_types",
    "_registered_supplements",
    "_registered_status_providers",
    "_registered_desktop_surface_providers",
    "_registered_services",
    "_page_handlers",
    "_event_registrations",
    "_webhook_registrations",
)


def _capture(bridge: RealBotAPI) -> dict[str, Any]:
    return {name: copy(getattr(bridge, name)) for name in _CONTAINERS}


def _sources(api: RealBotAPI) -> Iterator[tuple[str, str, Any, tuple[str, ...], Any]]:
    owner = api._plugin_id
    for entry in api._registered_commands.values():
        arguments = [
            (
                a.name,
                a.description,
                a.type,
                a.required,
                a.completer is not None,
                a.choices if not callable(a.choices) else "dynamic",
            )
            for a in entry.arguments
        ]
        yield (
            "command",
            entry.name,
            entry,
            entry.aliases,
            (entry.description, arguments),
        )
    for tool in api._registered_tools.values():
        if (
            not isinstance(tool.parameters, dict)
            or tool.parameters.get("type", "object") != "object"
            or not isinstance(tool.description, str)
            or not isinstance(tool.scope, str)
            or type(tool.requires_admin) is not bool
            or type(tool.parallel_safe) is not bool
            or not callable(tool.handler)
        ):
            raise ValueError("Invalid plugin tool declaration")
        yield (
            "tool",
            tool.name,
            tool,
            (),
            (
                tool.description,
                tool.parameters,
                tool.scope,
                tool.requires_admin,
                tool.parallel_safe,
            ),
        )
    for service in api._registered_services.values():
        yield "service", f"{owner}:{service.name}", service, (), service.desktop
    for key, supplement in api._registered_supplements.items():
        yield (
            "supplement",
            key,
            supplement,
            (),
            (
                supplement.channel,
                supplement.instruction,
                bool(supplement.context_provider),
            ),
        )
    for key, status in api._registered_status_providers.items():
        yield "status", key, status, (), status.label
    for surface in api._registered_desktop_surface_providers.values():
        yield (
            "surface",
            surface.key,
            surface,
            (),
            (surface.target, surface.kind, surface.priority),
        )
    for page_id, handler in api._page_handlers.items():
        yield "page", f"{owner}:{page_id}", handler, (), page_id
    for key, channel in api._registered_channels.items():
        yield "channel", key, channel, (), key
    for key, provider in api._registered_provider_types.items():
        yield "provider", key, provider, (), provider[1:]
    for event in api._event_registrations:
        # Reordering or removing one subscription must not rebind a sibling.
        type_name = f"{event.event_type.__module__}.{event.event_type.__qualname__}"
        yield (
            "event",
            f"{owner}:{type_name}:{event.registration_id}",
            event,
            (),
            type_name,
        )
    if api._webhook_registrations:
        from nahida_bot.gateway.services.webhost import (
            _normalize_method,
            _normalize_path,
        )

        for hook in api._webhook_registrations:
            yield (
                "webhook",
                _normalize_path(hook.path),
                hook,
                (),
                sorted(_normalize_method(m) for m in hook.methods),
            )


class ChannelProxy:
    """Hold a generation-bound channel endpoint, not a reusable consumer."""

    def __init__(self, calls: PluginCalls, route: Route) -> None:
        self.channel_id = route.name
        self._calls = calls
        self._route = route

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        value = getattr(self._route.raw, name)
        if inspect.iscoroutinefunction(value):
            return self._calls.wrap(self._route, value, receipt=name == "send_message")
        if callable(value):
            return self._calls.wrap_sync(self._route, value)
        if isinstance(value, (str, int, bool, type(None))):
            return value
        raise AttributeError(name)


class ProviderProxy:
    """A cached provider cannot make requests on a retired plugin's behalf."""

    def __init__(
        self,
        calls: PluginCalls,
        route: Route,
        value: Any,
        release: Callable[[ProviderProxy, bool], None],
    ) -> None:
        self._calls = calls
        self._route = route
        self._value = value
        self._release = release
        self._closing: asyncio.Event | None = None

    @property
    def plugin_owner(self) -> str:
        return self._calls.lease.owner

    @property
    def usage_recorder(self) -> Any:
        return self._value.usage_recorder

    @usage_recorder.setter
    def usage_recorder(self, value: Any) -> None:
        if self._closing is not None or not self._calls.catalog.core.active(
            self._calls.lease
        ):
            raise PermissionError("Provider retired")
        self._value.usage_recorder = value

    def _ensure_open(self) -> None:
        if self._closing is not None:
            raise PermissionError("Provider retired")

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        self._ensure_open()
        value = getattr(self._value, name)
        if not callable(value):
            return value

        # The plugin can remain active after this provider was closed.
        # Recheck saved methods inside the scheduled callback as well.
        def invoke(*args: Any, **kwargs: Any) -> Any:
            self._ensure_open()
            return value(*args, **kwargs)

        if inspect.iscoroutinefunction(value) or name in (
            "chat",
            "query_quota",
            "embed_texts",
        ):
            return self._calls.wrap(self._route, invoke)
        return self._calls.wrap_sync(self._route, invoke)

    async def _drain(self) -> None:
        # Only the lifecycle's bounded drain waits for an in-progress close.
        # Application.stop can revisit cached handles after that deadline.
        if self._closing is None:
            await self.close()
        else:
            await self._closing.wait()

    async def close(self) -> None:
        if self._closing is not None:
            return
        self._closing = asyncio.Event()
        clean = False
        try:
            close = getattr(self._value, "close", None)
            if close is not None:
                result = close()
                if inspect.isawaitable(result):
                    await result
            clean = True
        finally:
            self._release(self, clean)
            self._closing.set()


class CatalogRoutes:
    def __init__(self, bridge: RealBotAPI, calls: PluginCalls):
        self.api = bridge
        self.calls = calls
        self.catalog = calls.catalog
        self.declared = copy(bridge)
        vars(self.declared).update(_capture(bridge))
        self._routes: dict[tuple[str, str], Route] = {}
        self._undo: dict[int, Callable[[], Any]] = {}
        self._providers: set[ProviderProxy] = set()
        self._provider_close_failed = False
        self.kb_instance: Any = None

    def _release_provider(self, provider: ProviderProxy, clean: bool) -> None:
        self._providers.discard(provider)
        if not clean:
            self._provider_close_failed = True

    async def close_providers(self) -> None:
        # Start every close before the common lifecycle deadline expires.
        results = await asyncio.gather(
            *(provider._drain() for provider in self._providers), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        if self._provider_close_failed:
            raise RuntimeError("A provider did not close cleanly")

    def change(self, change: Callable[[], Any], *, expected: int | None = None) -> Any:
        """Confirm a dynamic registration synchronously in the owning loop."""
        if self.calls.preparing:
            return change()
        previous = _capture(self.declared)
        try:
            result = change()
            self.publish(expected)
            return result
        except BaseException:
            vars(self.declared).update(previous)
            raise

    def _collect(self) -> dict[tuple[str, str], Route]:
        routes = {}
        for kind, name, value, aliases, meta in _sources(self.declared):
            key = (kind, name)
            if key in routes:
                raise KeyError(f"Duplicate {kind} registration")
            old = self._routes.get(key)
            if old is not None and old.raw is value:
                routes[key] = old
                continue
            digest = fingerprint(kind, name, aliases, meta)
            routes[key] = Route(
                kind, name, self.catalog.new_ref(), digest, value, aliases
            )
        if self.kb_instance is not None:
            key = ("lifecycle", "knowledge_base")
            routes[key] = self._routes.get(key) or Route(
                *key, self.catalog.new_ref(), fingerprint(*key), self.kb_instance
            )
        return routes

    def validate_replacement(self) -> None:
        """Reject a broken candidate before interrupting the live package."""
        self.catalog.core.validate_replacement(
            self.calls.lease,
            [
                item
                for route in self._collect().values()
                for item in route.declarations()
            ],
        )

    def publish(self, expected: int | None = None) -> int:
        core = self.catalog.core
        selected = core.version if expected is None else expected
        with self.catalog.publishing():
            routes = self._collect()
            additions = [r for k, r in routes.items() if self._routes.get(k) is not r]
            removals = [r for k, r in self._routes.items() if routes.get(k) is not r]
            # Trampolines installed during preparation cannot enter a callback
            # until publish grants the matching reference. No await here.
            try:
                for route in additions:
                    self.catalog.attach(route.ref, self._install(route))
                version = core.publish(
                    self.calls.lease,
                    selected,
                    [d for r in routes.values() for d in r.declarations()],
                )
            except BaseException:
                for route in reversed(additions):
                    self._remove(route)
                raise
            for old in removals:
                self._remove(old)
            self._routes = routes
            self.calls.preparing = False
            self.api._generation = self.calls.lease.generation
            self.api._registrations_active = True
            if any(r.kind == "surface" for r in additions + removals):
                self._surfaces_changed()
            return version

    def _surfaces_changed(self) -> None:
        self.api._registered_desktop_surface_providers = (
            self.declared._registered_desktop_surface_providers.copy()
        )
        self.api._active_desktop_surface_providers = set(
            self.api._registered_desktop_surface_providers
        )
        if self.api._desktop_surface_registry:
            self.api._desktop_surface_registry._notify_changed()

    def _install(self, r: Route) -> Any:
        value = r.raw
        wrap = self.calls.wrap
        sync = self.calls.wrap_sync
        if r.kind == "lifecycle":
            names = (
                "list_collection_summaries",
                "get_collection_summary",
                "list_documents",
                "create_collection",
                "import_content",
                "search_documents",
                "retrieve_documents",
                "delete_collection",
                "get_embedding_status",
            )
            return SimpleNamespace(
                **{
                    name: (wrap if inspect.iscoroutinefunction(fn) else sync)(r, fn)
                    for name in names
                    if callable(fn := getattr(value, name, None))
                }
            )
        if r.kind == "tool":
            return replace(
                value,
                handler=wrap(r, value.handler),
                parameters=deepcopy(value.parameters),
            )
        if r.kind == "command":
            args = tuple(
                replace(
                    a,
                    choices=sync(r, a.choices) if callable(a.choices) else a.choices,
                    completer=wrap(r, a.completer) if a.completer else None,
                )
                for a in value.arguments
            )
            return replace(value, handler=wrap(r, value.handler), arguments=args)
        if r.kind in ("status", "service", "surface"):
            return replace(value, handler=wrap(r, value.handler))
        if r.kind == "supplement":
            return replace(
                value,
                filter=sync(r, value.filter) if value.filter else None,
                context_provider=wrap(r, value.context_provider)
                if value.context_provider
                else None,
            )
        if r.kind == "channel":
            return ChannelProxy(self.calls, r)
        return self._install_external(r)

    def _install_external(self, r: Route) -> Any:
        """These four host indexes also need explicit rollback callbacks."""
        api = self.api
        value = r.raw
        wrap = self.calls.wrap
        if r.kind == "page":
            page = r.name.split(":", 1)[1]
            handler = wrap(r, value)
            current = api._page_handlers.get(page)
            if (
                current is not None
                and self.catalog.resolve(r.kind, r.name) is not current
            ):
                raise KeyError("Page handler already registered")

            def undo_page() -> None:
                if api._page_handlers.get(page) is not handler:
                    return
                # On publication failure Rust still selects the previous ref.
                if self.catalog.reference(r.kind, r.name):
                    api._page_handlers[page] = self.catalog.resolve(r.kind, r.name)
                else:
                    del api._page_handlers[page]

            api._page_handlers[page] = handler
            self._undo[r.ref] = undo_page
            return handler
        if r.kind == "event":
            event = _EventRegistration(value.event_type, wrap(r, value.handler))
            api._activate_event_registration(event)
            self._undo[r.ref] = lambda: api._remove_event_registration(event)
            return event
        if r.kind == "webhook":
            hook = _WebhookRegistration(
                value.path, wrap(r, value.handler), value.methods
            )
            api._activate_webhook_registration(hook)
            self._undo[r.ref] = lambda: api._remove_webhook_registration(hook)
            return hook
        if r.kind == "provider":
            from nahida_bot.agent.providers.registry import (
                register_runtime_provider,
                unregister_runtime_provider,
            )

            factory, schema, description = value

            def create(config: dict[str, Any]) -> Any:
                provider = ProviderProxy(
                    self.calls, r, factory(config), self._release_provider
                )
                self._providers.add(provider)
                return provider

            bound = self.calls.wrap_sync(r, create)
            register_runtime_provider(
                r.name,
                bound,
                description=description,
                config_schema=deepcopy(schema),
                owner_plugin_id=api._plugin_id,
            )
            self._undo[r.ref] = lambda: unregister_runtime_provider(
                r.name, owner_plugin_id=api._plugin_id, expected_factory=bound
            )
            return bound
        raise ValueError("Unsupported plugin declaration")

    def _remove(self, route: Route) -> None:
        self.catalog.discard(route.ref)
        undo = self._undo.pop(route.ref, None)
        if undo is not None:
            undo()

    def retire(self) -> None:
        self.calls.revoke()
        self.api._registrations_active = False
        self.kb_instance = None
        active, self._routes = self._routes, {}
        for route in reversed(tuple(active.values())):
            self._remove(route)
        if self.api._active_desktop_surface_providers:
            self.api._registered_desktop_surface_providers.clear()
            self.api._active_desktop_surface_providers.clear()
            if self.api._desktop_surface_registry:
                self.api._desktop_surface_registry._notify_changed()
