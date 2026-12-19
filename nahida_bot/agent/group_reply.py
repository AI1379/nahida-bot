"""Separate public group dialogue from task execution and its tool history."""

from __future__ import annotations

import json

from nahida_bot.agent.context import ContextMessage, tool_transcript_groups
from nahida_bot.agent.providers import ToolDefinition
from nahida_bot.core.task_runtime.attention import Choice
from nahida_bot.core.task_runtime.slices import WorkItem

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


UPDATE_WORK = "update_group_work"


def work_selector(choices: tuple[Choice, ...], work: WorkItem) -> ToolDefinition:
    """A model can point at evidence, never supply authority or replacement text."""
    direct = not work.proactive and any(c.work_id != work.key for c in choices)
    options = [
        {
            "work_id": choice.work_id,
            "current": choice.work_id == work.key,
            "request_message_ids": choice.request_ids,
            "eligible_message_ids": choice.source_ids,
            "held": choice.held,
        }
        for choice in choices
    ]
    return ToolDefinition(
        name=UPDATE_WORK,
        description=(
            "Only for a clear follow-up from the original requester about an existing "
            "group task. Check who is answering whom, quotes, intervening talk and "
            "your own questions. Same sender alone is insufficient. If unrelated, "
            "continue normally. If consequential and ambiguous, clarify naturally. "
            "Use amend for a correction within scope, hold to withhold delivery while "
            "continuing safe preparation, resume only on explicit release, stop only "
            "for cancellation. Never use this to grant permissions or start new work. "
            "Call alone, without commentary. Cite only relevant eligible message IDs. "
            "The task will reconsider after a change. "
            + (
                "Include a brief reply when directly asked to change another task. "
                if direct
                else "Apply the change silently. "
            )
            + "Do not announce IDs, progress or internal decisions. Available work: "
            + json.dumps(options, ensure_ascii=False, separators=(",", ":"))
        ),
        parameters={
            "type": "object",
            "properties": {
                "work_id": {"type": "string"},
                "source_message_ids": {"type": "array", "items": {"type": "string"}},
                "action": {
                    "type": "string",
                    "enum": ["amend", "hold", "resume", "stop"],
                },
                **({"reply": {"type": "string"}} if direct else {}),
            },
            "required": ["work_id", "source_message_ids", "action"],
            "additionalProperties": False,
        },
    )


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
