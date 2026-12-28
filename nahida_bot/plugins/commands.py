"""Command registry and message-to-command matcher.

Public types (CommandResult, CommandHandlerResult, CommandInfo, CommandMatch)
are defined in nahida_bot_sdk.commands. Internal infrastructure stays here.
"""

# pyright: reportUnusedImport=false

from __future__ import annotations

import re
from collections.abc import MutableMapping
from nahida_bot.plugins.catalog import CatalogView, NativeCatalog
from dataclasses import dataclass
from typing import Awaitable, Callable

import structlog

from nahida_bot.core.task_runtime.permits import PermitPool

from nahida_bot_sdk.commands import (  # noqa: F401
    CommandArgument,
    CommandHandlerResult,
    CommandInfo,
    CommandMatch,
    CommandResult,
    CompletionChoice,
    CompletionChoiceLike,
    CompletionQuery,
)

logger = structlog.get_logger(__name__)


@dataclass(slots=True, frozen=True)
class CommandEntry:
    """A registered command with its handler and metadata."""

    name: str
    handler: Callable[..., Awaitable[CommandHandlerResult]]
    description: str
    aliases: tuple[str, ...]
    plugin_id: str
    arguments: tuple[CommandArgument, ...] = ()

    def to_info(self) -> CommandInfo:
        """Return public metadata for this command."""
        return CommandInfo(
            name=self.name,
            description=self.description,
            aliases=self.aliases,
            plugin_id=self.plugin_id,
            arguments=self.arguments,
        )


class CommandRegistry:
    """Registry mapping command names and aliases to their handlers."""

    def __init__(self, catalog: NativeCatalog | None = None) -> None:
        self._commands: MutableMapping[str, CommandEntry] = (
            catalog.view("command") if catalog else {}
        )
        self.permits: PermitPool | None = None
        self._epoch = 0
        self._generations: dict[str, int] = {}

    def generation(self, command: str) -> int:
        if isinstance(self._commands, CatalogView):
            return self._commands.generation(command)
        return self._generations.get(command, 0)

    def register(self, entry: CommandEntry) -> None:
        """Register a command and its aliases.

        Raises ``KeyError`` if the name or any alias is already taken.
        """
        names = [entry.name, *entry.aliases]
        seen: set[str] = set()
        for name in names:
            if name in seen:
                raise KeyError(
                    f"Command name or alias '{name}' is duplicated in plugin "
                    f"'{entry.plugin_id}'"
                )
            seen.add(name)
            if name in self._commands:
                existing = self._commands[name]
                raise KeyError(
                    f"Command '{name}' is already registered by plugin "
                    f"'{existing.plugin_id}'"
                )
        self._epoch += 1
        self._generations[entry.name] = self._epoch
        for name in names:
            self._commands[name] = entry

    def unregister(self, name: str) -> None:
        """Remove a command by its primary name (also removes aliases)."""
        entry = self._commands.pop(name, None)
        if entry is not None:
            self._generations.pop(entry.name, None)
            self._commands.pop(entry.name, None)
            for alias in entry.aliases:
                self._commands.pop(alias, None)

    def get(self, name: str) -> CommandEntry | None:
        """Look up a command by name or alias."""
        return self._commands.get(name)

    def all_commands(self) -> list[CommandEntry]:
        """Return unique command entries (deduplicated by primary name)."""
        seen: set[str] = set()
        result: list[CommandEntry] = []
        for entry in self._commands.values():
            if entry.name not in seen:
                seen.add(entry.name)
                result.append(entry)
        return result

    def unregister_by_plugin(self, plugin_id: str) -> int:
        """Remove all commands owned by a plugin. Returns count of primary names removed."""
        to_remove: set[str] = set()
        for entry in self._commands.values():
            if entry.plugin_id == plugin_id:
                to_remove.add(entry.name)
        for name in to_remove:
            self.unregister(name)
        return len(to_remove)


# Pattern: optional leading @mention, then /command, then rest as args.
_COMMAND_PATTERN = re.compile(
    r"^\s*(@\S+\s+)?"  # optional @mention + space
    r"([/!])(\w+)"  # prefix char (/ or !) + command name
    r"(?:\s+(.*))?$",  # optional args after space
    re.DOTALL,
)


class CommandMatcher:
    """Parse a message string to extract command name and arguments.

    Supports configurable prefix characters (default ``/``). Automatically
    strips leading @mention tokens so that ``@bot /help`` is treated the
    same as ``/help``.
    """

    def __init__(self, prefix: str = "/") -> None:
        self._prefix = prefix

    def match(self, text: str, *, prefix: str = "") -> CommandMatch:
        """Try to extract a command from message text."""
        effective_prefix = prefix or self._prefix
        if not text:
            return CommandMatch(matched=False)

        stripped = text.strip()
        m = _COMMAND_PATTERN.match(stripped)
        if m is None:
            return CommandMatch(matched=False)

        actual_prefix = m.group(2)
        command_name = m.group(3)
        args = (m.group(4) or "").strip()

        if actual_prefix != effective_prefix:
            return CommandMatch(matched=False)

        return CommandMatch(matched=True, name=command_name, args=args)


# ── Argument completion ───────────────────────────────────────


async def run_argument_completion(
    argument: CommandArgument, query: CompletionQuery
) -> list[CompletionChoice]:
    """Run completion for one argument according to its declaration.

    ``choices`` (static or lazy) are prefix-filtered by ``partial``;
    a ``completer`` receives the raw query and does its own filtering.
    Exceptions never propagate — a failing completer yields no suggestions.
    """
    try:
        if argument.completer is not None:
            raw = await argument.completer(query)
            return [_coerce_choice(item) for item in raw]
        if argument.choices is not None:
            values = (
                argument.choices() if callable(argument.choices) else argument.choices
            )
            partial = query.partial.strip().lower()
            candidates = [
                value
                for value in (str(v) for v in values)
                if not partial or value.lower().startswith(partial)
            ]
            return [CompletionChoice(value=value) for value in sorted(candidates)]
    except Exception:  # noqa: BLE001 - completion must never raise
        logger.exception(
            "command.completion_failed",
            command=query.command,
            argument=query.argument,
        )
    return []


def _coerce_choice(item: CompletionChoiceLike) -> CompletionChoice:
    if isinstance(item, CompletionChoice):
        return item
    return CompletionChoice(value=str(item))
