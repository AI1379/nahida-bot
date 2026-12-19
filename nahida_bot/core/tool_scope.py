"""Trusted upper bound on tools that a running caller may delegate."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ToolScope:
    # None leaves the registry unrestricted. An empty set grants no tools.
    allowlist: frozenset[str] | None = None
    denylist: frozenset[str] = frozenset()

    def narrow(
        self,
        *,
        allowlist: frozenset[str] | None = None,
        denylist: frozenset[str] = frozenset(),
    ) -> "ToolScope":
        denied = self.denylist | denylist
        if self.allowlist is not None:
            allowlist = (
                self.allowlist if allowlist is None else self.allowlist & allowlist
            )
        return ToolScope(None if allowlist is None else allowlist - denied, denied)


current_tool_scope: ContextVar[ToolScope] = ContextVar(
    "current_tool_scope", default=ToolScope()
)


@contextmanager
def restrict_delegation(
    *,
    allowlist: frozenset[str] | None = None,
    denylist: frozenset[str] = frozenset(),
) -> Iterator[ToolScope]:
    """Propagate restrictions through async tool handlers and restore on exit."""
    scope = current_tool_scope.get().narrow(allowlist=allowlist, denylist=denylist)
    token = current_tool_scope.set(scope)
    try:
        yield scope
    finally:
        current_tool_scope.reset(token)
