"""Composable definitions for plugin-provided agent tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, Protocol, Self


ToolHandler = Callable[..., Awaitable[str]]


class ToolFailure(str):
    """Explicit non-retryable failure, still text for direct SDK callers.

    Only the declaring handler can classify its result. Plain strings, including
    quoted errors from a document, must pass through unchanged.
    """

    code: str

    def __new__(cls, code: str, message: str) -> Self:
        result = super().__new__(cls, message)
        result.code = code
        return result


class ToolRegistrar(Protocol):
    """Minimal registration surface required by plugin tool collections."""

    def register_tool(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: ToolHandler,
        *,
        requires_admin: bool = False,
        scope: str = "",
        parallel_safe: bool = False,
    ) -> None: ...


@dataclass(slots=True, frozen=True)
class PluginToolDefinition:
    """One plugin-owned tool before runtime ownership is attached."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    requires_admin: bool = False
    scope: str = ""
    parallel_safe: bool = False

    def register(self, registrar: ToolRegistrar) -> None:
        """Register this definition through the stable plugin API."""
        registrar.register_tool(
            self.name,
            self.description,
            self.parameters,
            self.handler,
            requires_admin=self.requires_admin,
            scope=self.scope,
            parallel_safe=self.parallel_safe,
        )


def register_tool_definitions(
    registrar: ToolRegistrar,
    definitions: Iterable[PluginToolDefinition],
) -> None:
    """Register a cohesive set of plugin tools in declaration order."""
    for definition in definitions:
        definition.register(registrar)
