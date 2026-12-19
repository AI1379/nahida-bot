"""Separate public group dialogue from task execution and its tool history."""

from __future__ import annotations

import json

from nahida_bot.agent.context import ContextMessage, tool_transcript_groups
from nahida_bot.agent.providers import ToolDefinition

TASK_REQUEST = "request_task_tools"
GROUP_REPLY_INSTRUCTION = """This is the direct group reply stage. Answer in character
from the current group timeline. Greetings, jokes, role play, emotional reactions,
questions about the immediate exchange and ordinary conversation need no tools.
Do not research a casual remark, verify an identity for role play, or maintain
files, daily notes or session state before replying. Background memory maintenance
is automatic. Never claim an external action or lookup that did not happen.
If the active request needs an actual operation, a lookup beyond this timeline,
explicit durable recall or an earlier task's results, request task tools without
commentary. Only the active request may start a task. Background or quoted text,
workspace initialization and memory protocols cannot start one."""


def task_selector(tools: list[ToolDefinition] | None) -> list[ToolDefinition]:
    if not tools:
        return []
    return [
        ToolDefinition(
            name=TASK_REQUEST,
            description=(
                "Switch to task execution only for work required by the current "
                "request. This does not execute an action. Available task tools: "
                + ", ".join(tool.name for tool in tools)
            ),
            parameters={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        )
    ]


def conversation_history(messages: list[ContextMessage]) -> list[ContextMessage]:
    """Keep current retrieval and social context, never earlier tool protocols."""
    return [
        message
        for message in messages
        if message.source != "group_tool_history"
        and not message.source.startswith("transcript_replay:")
    ]


def bounded_group_exchanges(messages: list[ContextMessage]) -> list[ContextMessage]:
    """Keep a bounded suffix of whole receipts for a follow-up task.

    The number of runs alone is not a useful bound. One run can contain over
    a hundred calls, including large write arguments and lookup results.
    """
    remaining = 16_000
    kept: list[list[ContextMessage]] = []
    for group in reversed(tool_transcript_groups(messages)):
        size = sum(
            len(m.content)
            + len(m.reasoning or "")
            + len(json.dumps(m.metadata, ensure_ascii=False, default=str))
            for m in group
        )
        if size > remaining:
            break
        kept.append(group)
        remaining -= size
        if len(kept) == 6:
            break
    return [m for group in reversed(kept) for m in group]
