"""Workspace file tools for the builtin commands plugin."""

from __future__ import annotations

from typing import Any

from nahida_bot.agent.tool_output import READ_OUTPUT, current_output_window
from nahida_bot.plugins.tooling import PluginToolDefinition, ToolFailure
from nahida_bot.workspace.exceptions import WorkspaceError, WorkspacePathError
from nahida_bot_sdk.api import BotAPI


_READ_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": (
                "Path relative to the workspace root. Absolute paths and paths "
                "that escape the workspace are rejected."
            ),
        },
        "start_line": {
            "type": "integer",
            "minimum": 1,
            "description": "First line (1-based).",
        },
        "line_count": {
            "type": "integer",
            "minimum": 1,
            "description": "Number of lines to read.",
        },
    },
    "required": ["path"],
    "additionalProperties": False,
}

_WRITE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": (
                "Path relative to the workspace root. Absolute paths and paths "
                "that escape the workspace are rejected."
            ),
        },
        "content": {
            "type": "string",
            "description": "Text content to write.",
        },
    },
    "required": ["path", "content"],
    "additionalProperties": False,
}


class WorkspaceTools:
    """Define and execute text operations scoped to the active workspace."""

    def __init__(self, api: BotAPI) -> None:
        self._api = api

    def definitions(self) -> tuple[PluginToolDefinition, ...]:
        """Return the workspace tools exposed to the model."""
        return (
            PluginToolDefinition(
                name="workspace_read",
                description=(
                    "Read a UTF-8 text file from the current workspace. The path "
                    "must be relative to the workspace root; absolute paths are "
                    "rejected. The workspace root is the same directory exec uses "
                    "as its default working directory, so reuse paths produced by "
                    "exec as relative paths, not absolute ones. Use start_line and "
                    "line_count for a range. Never overwrite a file from a partial read."
                ),
                parameters=_READ_PARAMETERS,
                handler=self.read,
                parallel_safe=True,
            ),
            PluginToolDefinition(
                name=READ_OUTPUT,
                description=(
                    "Read an omitted part of a tool result by preview.ref in this run. "
                    "Use zero-based character offset and follow next_offset. "
                    "Do not rerun a command to recover its output."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "ref": {"type": "string"},
                        "offset": {"type": "integer", "minimum": 0},
                        "limit": {"type": "integer", "minimum": 1},
                    },
                    "required": ["ref"],
                    "additionalProperties": False,
                },
                handler=self.read_output,
                parallel_safe=True,
            ),
            PluginToolDefinition(
                name="workspace_write",
                description=(
                    "Write UTF-8 text content to a file in the current workspace. "
                    "The path must be relative to the workspace root; absolute paths "
                    "are rejected. Same workspace root as workspace_read and exec."
                ),
                parameters=_WRITE_PARAMETERS,
                handler=self.write,
                requires_admin=True,
            ),
        )

    @staticmethod
    async def read_output(ref: str, offset: int = 0, limit: int = 4000) -> str:
        window = current_output_window.get()
        if window is None:
            return ToolFailure("output_unavailable", "No active tool output window.")
        try:
            return window.read(ref, offset, limit)
        except ValueError as exc:
            return ToolFailure("output_unavailable", str(exc))

    async def read(
        self, path: str, start_line: int = 1, line_count: int | None = None
    ) -> str:
        """Read one workspace-relative UTF-8 file."""
        if (
            type(start_line) is not int
            or start_line < 1
            or (
                line_count is not None
                and (type(line_count) is not int or line_count < 1)
            )
        ):
            return ToolFailure(
                "invalid_line_range",
                "Line numbers and counts must be positive integers.",
            )
        try:
            text = await self._api.workspace_read(path)
            if start_line == 1 and line_count is None:
                return text
            start = start_line - 1
            end = None if line_count is None else start + line_count
            return "".join(text.splitlines(keepends=True)[start:end])
        except WorkspacePathError as exc:
            return (
                f"Error: {exc}. workspace_read only accepts paths relative to "
                "the workspace root."
            )
        except WorkspaceError as exc:
            return f"Error reading workspace file: {exc}"

    async def write(self, path: str, content: str) -> str:
        """Write one workspace-relative UTF-8 file."""
        try:
            await self._api.workspace_write(path, content)
        except WorkspacePathError as exc:
            return (
                f"Error: {exc}. workspace_write only accepts paths relative to "
                "the workspace root."
            )
        except WorkspaceError as exc:
            return f"Error writing workspace file: {exc}"
        return f"Written workspace file: {path}"
