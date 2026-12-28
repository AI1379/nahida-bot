"""Central registries for tools, event handlers, and prompt supplements."""

from __future__ import annotations

import asyncio
from collections.abc import MutableMapping
from nahida_bot.plugins.catalog import CatalogView, NativeCatalog
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import structlog

if TYPE_CHECKING:
    from nahida_bot_sdk.messaging import AgentContextRequest, MessageContext


@dataclass(slots=True, frozen=True)
class ToolEntry:
    """A registered tool with its metadata and handler."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema
    handler: Callable[..., Awaitable[str]]
    plugin_id: str
    requires_admin: bool = False
    # Optional scope mode (e.g. "chat_domain"): instead of the binary admin
    # gate, visibility follows the sender's chat-domain (identity/authorization).
    scope: str = ""
    parallel_safe: bool = False


@dataclass(slots=True, frozen=True)
class HandlerEntry:
    """A registered event handler with ownership tracking."""

    event_type: type
    handler: Callable[..., Awaitable[None]]
    plugin_id: str


class ToolRegistry:
    """Registry mapping tool names to their definitions and handlers."""

    def __init__(self, catalog: NativeCatalog | None = None) -> None:
        self._tools: MutableMapping[str, ToolEntry] = (
            catalog.view("tool") if catalog else {}
        )
        self._generation = 0
        self._registered: dict[str, int] = {}

    def generation(self, name: str) -> int:
        """Incarnation of this registration, even if the same object is reused."""
        if isinstance(self._tools, CatalogView):
            return self._tools.generation(name)
        return self._registered.get(name, 0)

    def register(self, entry: ToolEntry) -> None:
        """Register a tool. Raises KeyError if the name is already taken."""
        if entry.name in self._tools:
            existing = self._tools[entry.name]
            raise KeyError(
                f"Tool '{entry.name}' is already registered by plugin "
                f"'{existing.plugin_id}'"
            )
        self._tools[entry.name] = entry
        self._generation += 1
        self._registered[entry.name] = self._generation

    def unregister(self, name: str) -> None:
        """Remove a tool by name."""
        self._tools.pop(name, None)
        self._registered.pop(name, None)

    def get(self, name: str) -> ToolEntry | None:
        """Look up a tool by name."""
        return self._tools.get(name)

    def all(self) -> list[ToolEntry]:
        """Return all registered tools."""
        return list(self._tools.values())

    def unregister_by_plugin(self, plugin_id: str) -> int:
        """Remove all tools owned by a plugin. Returns count removed."""
        to_remove = [
            name for name, entry in self._tools.items() if entry.plugin_id == plugin_id
        ]
        for name in to_remove:
            self.unregister(name)
        return len(to_remove)


class HandlerRegistry:
    """Registry tracking which plugin registered which event handlers."""

    def __init__(self) -> None:
        self._handlers: list[HandlerEntry] = []

    def register(self, entry: HandlerEntry) -> None:
        """Record an event handler registration."""
        self._handlers.append(entry)

    def unregister(
        self,
        handler: Callable[..., Awaitable[None]],
        plugin_id: str,
    ) -> bool:
        """Remove one handler owned by a plugin. Returns whether it was found."""
        for index, entry in enumerate(self._handlers):
            if entry.plugin_id == plugin_id and entry.handler is handler:
                self._handlers.pop(index)
                return True
        return False

    def unregister_by_plugin(self, plugin_id: str) -> list[HandlerEntry]:
        """Remove all handlers owned by a plugin. Returns removed entries."""
        kept: list[HandlerEntry] = []
        removed: list[HandlerEntry] = []
        for entry in self._handlers:
            if entry.plugin_id == plugin_id:
                removed.append(entry)
            else:
                kept.append(entry)
        self._handlers = kept
        return removed

    def handlers_for_plugin(self, plugin_id: str) -> list[HandlerEntry]:
        """Return all handlers owned by a plugin."""
        return [e for e in self._handlers if e.plugin_id == plugin_id]


@dataclass(slots=True, frozen=True)
class PromptSupplementEntry:
    """A registered prompt supplement with conditional injection logic."""

    key: str
    instruction: str
    plugin_id: str
    channel: str | None = None
    filter: Callable[["MessageContext"], bool] | None = field(default=None, repr=False)
    context_provider: (
        Callable[["AgentContextRequest"], Awaitable[str | None]] | None
    ) = field(default=None, repr=False)


class PromptSupplementRegistry:
    """Registry mapping keys to prompt supplement entries with match logic."""

    def __init__(self, catalog: NativeCatalog | None = None) -> None:
        self._entries: MutableMapping[str, PromptSupplementEntry] = (
            catalog.view("supplement") if catalog else {}
        )
        self._epochs: dict[str, int] = {}
        self._epoch = 0

    def register(self, entry: PromptSupplementEntry) -> None:
        """Register a prompt supplement. Raises KeyError if the key is already taken."""
        if entry.key in self._entries:
            existing = self._entries[entry.key]
            raise KeyError(
                f"Prompt supplement '{entry.key}' is already registered by plugin "
                f"'{existing.plugin_id}'"
            )
        self._entries[entry.key] = entry
        self._epoch += 1
        self._epochs[entry.key] = self._epoch

    def unregister(self, key: str) -> None:
        """Remove a prompt supplement by key."""
        self._entries.pop(key, None)
        self._epochs.pop(key, None)

    def get(self, key: str) -> PromptSupplementEntry | None:
        """Look up a prompt supplement by key."""
        return self._entries.get(key)

    def all(self) -> list[PromptSupplementEntry]:
        """Return all registered prompt supplements."""
        return list(self._entries.values())

    def unregister_by_plugin(self, plugin_id: str) -> int:
        """Remove all prompt supplements owned by a plugin. Returns count removed."""
        to_remove = [k for k, e in self._entries.items() if e.plugin_id == plugin_id]
        for k in to_remove:
            self.unregister(k)
        return len(to_remove)

    def get_matching(self, context: "MessageContext") -> list[str]:
        """Return instruction strings for all entries whose conditions match."""
        results: list[str] = []
        for entry in self._entries.values():
            if entry.context_provider is not None:
                continue
            if entry.channel is not None and entry.channel != context.channel:
                continue
            if entry.filter is not None and not entry.filter(context):
                continue
            results.append(entry.instruction)
        return results

    def _generation(self, key: str) -> int | None:
        if isinstance(self._entries, CatalogView):
            return self._entries.generation(key)
        return self._epochs.get(key)

    async def collect_context(
        self, request: "AgentContextRequest"
    ) -> list[tuple[str, str]]:
        """Take immutable, bounded snapshots; disabled plugins cannot inject."""
        result: list[tuple[str, str]] = []
        for entry in list(self._entries.values()):
            if entry.context_provider is None:
                continue
            epoch = self._generation(entry.key)
            try:
                text = await asyncio.wait_for(entry.context_provider(request), 10.0)
                if self._generation(entry.key) != epoch:
                    continue
                if isinstance(text, str) and text.strip():
                    result.append((entry.key, text[:4000]))
            except Exception:
                structlog.get_logger(__name__).warning(
                    "plugin.context_provider_failed", key=entry.key, exc_info=True
                )
        return result


@dataclass(slots=True, frozen=True)
class StatusProviderEntry:
    """A registered status provider that contributes text to /status output."""

    key: str
    label: str
    handler: Callable[..., Awaitable[str | None]]
    plugin_id: str


class StatusProviderRegistry:
    """Registry mapping keys to status provider entries."""

    def __init__(self, catalog: NativeCatalog | None = None) -> None:
        self._entries: MutableMapping[str, StatusProviderEntry] = (
            catalog.view("status") if catalog else {}
        )

    def register(self, entry: StatusProviderEntry) -> None:
        """Register a status provider. Raises KeyError if key is taken."""
        if entry.key in self._entries:
            existing = self._entries[entry.key]
            raise KeyError(
                f"Status provider '{entry.key}' is already registered by plugin "
                f"'{existing.plugin_id}'"
            )
        self._entries[entry.key] = entry

    def unregister(self, key: str) -> None:
        """Remove a status provider by key."""
        self._entries.pop(key, None)

    def all(self) -> list[StatusProviderEntry]:
        """Return all registered status providers."""
        return list(self._entries.values())

    def unregister_by_plugin(self, plugin_id: str) -> int:
        """Remove all status providers owned by a plugin. Returns count removed."""
        to_remove = [k for k, e in self._entries.items() if e.plugin_id == plugin_id]
        for k in to_remove:
            self._entries.pop(k, None)
        return len(to_remove)
