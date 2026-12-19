"""Bound tool results in the live prompt. Originals belong to this run only."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

import structlog

if TYPE_CHECKING:
    from nahida_bot.agent.context import ContextMessage
    from nahida_bot.agent.tokenization import Tokenizer
    from nahida_bot.core.config import AgentConfig

logger = structlog.get_logger(__name__)
READ_OUTPUT = "read_tool_output"
DEFAULT_LIMITS = {
    "workspace_read": 8000,
    "read_chat_history": 4000,
    "search_chat_history": 3000,
    "memory_read": 3000,
    "memory_get": 3000,
    "recall_cross_chat": 3000,
    READ_OUTPUT: 3000,
}


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _body(payload: dict) -> str:
    if error := payload.get("error"):
        return str(error.get("message") or "")
    output = payload.get("output")
    return output if isinstance(output, str) else _json(output)


class ToolOutputWindow:
    """Hold references to already recorded tool messages, never shared between runs."""

    def __init__(self, tokenizer: Tokenizer, config: AgentConfig, *, pageable: bool):
        self.count = tokenizer.count_tokens
        self.default = config.tool_output_token_limit
        self.limits = DEFAULT_LIMITS | config.tool_output_token_overrides
        self.pageable = pageable
        self._originals: dict[str, str] = {}
        self._seen: dict[tuple[str, str], str] = {}

    def clear(self) -> None:
        self._originals.clear()
        self._seen.clear()

    def _fit(self, render: Callable[[int], str], size: int, budget: int) -> str:
        # Measure the complete serialized envelope, including JSON escaping.
        low, high = 0, min(size, budget * 12)
        best = render(0)
        while low <= high:
            mid = (low + high) // 2
            candidate = render(mid)
            if self.count(candidate) <= budget:
                best = candidate
                low = mid + 1
            else:
                high = mid - 1
        return best

    def project(
        self, message: ContextMessage, *, share: int | None = None
    ) -> ContextMessage:
        name = str((message.metadata or {}).get("tool_name", ""))
        limit = self.limits.get(name, self.default)
        if share is not None:
            limit = min(limit, max(256, share))
        original = message.content
        tokens = self.count(original)
        if tokens <= limit:
            return message

        payload = json.loads(original)
        body = _body(payload)
        key = (name, original)
        reference = self._seen.get(key)
        duplicate = reference is not None
        metadata: dict[str, object] = {"truncated": True, "total_chars": len(body)}
        if self.pageable and name != READ_OUTPUT:
            if not reference:
                reference = uuid4().hex
                self._originals[reference] = original
                self._seen[key] = reference
            metadata.update(ref=reference, read_with=READ_OUTPUT)
            if duplicate:
                metadata["duplicate"] = True

        # Error receipts must remain errors even when their diagnostics are huge.
        error = payload.get("error")

        def render(length: int) -> str:
            head = (length + 1) // 2
            tail = length - head
            excerpt = (
                body
                if length == len(body)
                else body[:head] + "\n…[omitted]…\n" + (body[-tail:] if tail else "")
            )
            return _json(
                {
                    "status": payload["status"],
                    "output": None if error else excerpt,
                    "error": dict(error, message=excerpt) if error else None,
                    "logs": [],
                    "preview": metadata,
                }
            )

        # A long, possibly escaped provider error code can itself overflow a
        # small configured budget. Prefer its exact code over optional hints.
        if self.count(render(0)) > limit:
            metadata.pop("read_with", None)
            metadata.pop("duplicate", None)
            if error and self.count(render(0)) > limit:
                error = dict(error, code="tool_error")
        preview = self._fit(render, 0 if duplicate else len(body), limit)
        if self.count(preview) > limit:
            preview = _json(
                {"status": payload["status"], "truncated": True, "ref": reference}
            )
        logger.debug(
            "agent_loop.tool_output_budgeted",
            tool_name=name,
            original_tokens=tokens,
            projected_tokens=self.count(preview),
            token_limit=limit,
            duplicate=duplicate,
        )
        return replace(message, content=preview)

    def read(self, ref: str, offset: int = 0, limit: int = 4000) -> str:
        """Read characters of the original output, not of its escaped envelope."""
        if ref not in self._originals:
            raise ValueError("Output reference is unavailable in this run.")
        if type(offset) is not int or type(limit) is not int or offset < 0 or limit < 1:
            raise ValueError("Expected a nonnegative offset and a positive limit.")
        text = _body(json.loads(self._originals[ref]))
        if offset > len(text):
            raise ValueError("Offset exceeds the original output length.")

        def render(length: int) -> str:
            end = offset + length
            next_offset = str(end) if end < len(text) else "end"
            return f"offset={offset} next_offset={next_offset}\n" + text[offset:end]

        # Charge escaping as it will appear in the outer tool receipt. Leave
        # room for status/log fields so a page never needs another reference.
        page = self._fit(
            lambda n: _json(render(n)),
            min(limit, len(text) - offset),
            self.limits[READ_OUTPUT] - 96,
        )
        return json.loads(page)


# Bound only while dispatching the built-in page reader through the usual
# authorization and tool registry path. No global session or workspace lookup.
current_output_window: ContextVar[ToolOutputWindow | None] = ContextVar(
    "current_output_window", default=None
)
