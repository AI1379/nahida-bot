"""Durable-memory tools for the builtin commands plugin."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import structlog

from nahida_bot.agent.memory.markdown import (
    MAX_TOOL_READ_CHARS,
    validate_memory_content,
)
from nahida_bot.plugins.tooling import PluginToolDefinition, ToolFailure
from nahida_bot_sdk.api import BotAPI


_logger = structlog.get_logger(__name__)

_KINDS = [
    "fact",
    "impression",
    "preference",
    "experience",
    "task",
    "decision",
    "procedure",
    "warning",
    "summary",
]
_VALID_KINDS = frozenset(_KINDS)
_VALID_AUDIENCES = frozenset({"current", "global"})
_VALID_SENSITIVITIES = frozenset({"public", "private", "secret_like"})
_VALID_VISIBILITIES = frozenset({"secret", "private_person", "chat_local", "shared"})
_VALID_SCOPE_TYPES = frozenset({"chat", "person", "account"})

_READ_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "preference_key": {
            "type": "string",
            "enum": ["address"],
            "description": "Use address to look up preferred and avoided names for the current person (or subject_account_key) exactly, without semantic ranking.",
        },
        "subject_account_key": {
            "type": "string",
            "description": "Optional exact channel:user:id when browsing a particular person's impressions or relationships. Does not expand visibility.",
        },
        "query": {
            "type": "string",
            "description": "Optional text to search for in memory lines.",
        },
        "max_length": {
            "type": "integer",
            "description": "Maximum characters to return. Default 10000.",
        },
        "category": {
            "type": "string",
            "enum": ["bot", "environment", "person", "chat", "relationship", "unknown"],
            "description": "Browse memory about the bot, environment, current person, chat, or relationships. Omit for semantic search.",
        },
    },
    "required": [],
    "additionalProperties": False,
}

_WRITE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "preference_key": {"type": "string", "enum": ["address"]},
        "preferred_name": {"type": "string", "maxLength": 40},
        "avoided_names": {
            "type": "array",
            "items": {"type": "string", "maxLength": 40},
            "maxItems": 10,
        },
        "address_scope": {
            "type": "string",
            "enum": ["chat", "person"],
            "description": "Default chat: this name applies only here. Person applies across otherwise visible contexts. Requires that person's own evidence.",
        },
        "subject": {
            "type": "string",
            "enum": [
                "bot",
                "environment",
                "current_sender",
                "chat",
                "relationship",
                "unknown",
            ],
            "description": "What the memory is about: bot self-knowledge, environment, current_sender's own facts/impressions, shared chat context, or an evidenced relationship. Unknown is never assumed to be the current user. Use kind=impression for qualified interpretations.",
        },
        "subject_account_key": {
            "type": "string",
            "description": "For a third party, their verified channel:user:id from cited conversation evidence; never infer from a display name.",
        },
        "relationship_accounts": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 4,
            "description": "Exact account keys of relationship participants. Requires original evidence_turn_ids identifying each participant; impressions must remain qualified, not facts about inner lives.",
        },
        "evidence_turn_ids": {
            "type": "array",
            "items": {"type": "integer"},
            "maxItems": 100,
            "description": "Original turn IDs in the current chat, required for third-party facts. Retain reporting uncertainty in the content.",
        },
        "content": {
            "type": "string",
            "description": "Concise memory text to append.",
        },
        "title": {
            "type": "string",
            "description": "Short descriptive title.",
        },
        "kind": {
            "type": "string",
            "enum": _KINDS,
            "description": "Content type. Default fact.",
        },
        "audience": {
            "type": "string",
            "enum": ["current", "global"],
            "description": (
                "Visibility intent. Default current. Use global only for public "
                "bot-wide knowledge that applies across every chat. Summaries "
                "cannot be global."
            ),
        },
        "sensitivity": {
            "type": "string",
            "enum": ["public", "private", "secret_like"],
            "description": (
                "Sensitivity tag (Piece A4). Default public — soft, recallable "
                "according to scope. Use 'private' when the user asks to keep it "
                "between you ('别告诉别人'/'私下'), or 'secret_like' for content "
                "that must NEVER leave this chat (e.g. sensitive personal matters "
                "you promised to keep secret). Raw credentials (passwords/api "
                "keys/tokens) are NEVER stored — do not use this to save them. "
                "private/secret_like notes are stored only in the protected durable "
                "store."
            ),
        },
        "visibility": {
            "type": "string",
            "enum": ["secret", "private_person", "chat_local", "shared"],
            "description": (
                "V3 unified disclosure boundary: 'secret' (this chat only, never "
                "crosses channels), 'private_person' (1:1 private chats with this "
                "person only, never in groups), 'chat_local' (current chat only, "
                "e.g. group nickname or local joke), 'shared' (public across chats)."
            ),
        },
        "pinned": {
            "type": "boolean",
            "description": (
                "Pin this memory to the Working Profile card (keep rare: only core "
                "standing traits or group background)."
            ),
        },
        "portable": {
            "type": "boolean",
            "description": (
                "Whether a public memory may be recalled outside its primary scope. "
                "Default true. Set false for current-chat-only social context such "
                "as a nickname used only in this group. This is independent from "
                "sensitivity."
            ),
        },
    },
    "required": ["content"],
    "additionalProperties": False,
}

_UPDATE_PROPERTIES: dict[str, Any] = {
    "preferred_name": {"type": "string", "maxLength": 40},
    "avoided_names": {
        "type": "array",
        "items": {"type": "string", "maxLength": 40},
        "maxItems": 10,
    },
    "address_scope": {"type": "string", "enum": ["chat", "person"]},
    "item_id": {"type": "string"},
    "content": {"type": "string"},
    "title": {"type": "string"},
    "kind": {"type": "string", "enum": _KINDS},
    "audience": {
        "type": "string",
        "enum": ["current", "global"],
        "description": (
            "Visibility intent. Default — keep existing audience. Use 'global' "
            "only to promote a public item to bot-wide visibility. Use 'current' "
            "to demote a global item back to the current chat scope."
        ),
    },
    "sensitivity": {
        "type": "string",
        "enum": ["public", "private", "secret_like"],
    },
    "visibility": {
        "type": "string",
        "enum": ["secret", "private_person", "chat_local", "shared"],
        "description": "Updated V3 visibility boundary. Omit to keep existing.",
    },
    "pinned": {
        "type": "boolean",
        "description": "Pin/unpin this memory in the Working Profile card. Omit to keep existing.",
    },
    "portable": {
        "type": "boolean",
        "description": (
            "Whether a public item may leave its primary scope during soft-scope "
            "recall. Omit to keep the existing value."
        ),
    },
}

_ARCHIVE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "item_id": {"type": "string"},
        "reason": {
            "type": "string",
            "description": "Short reason for the archival decision.",
        },
    },
    "required": ["item_id", "reason"],
    "additionalProperties": False,
}


@dataclass(slots=True, frozen=True)
class _MemoryUpdateRequest:
    item_id: str
    content: str
    title: str = ""
    kind: str = ""
    audience: str = ""
    target_scope_type: str = ""
    target_scope_id: str = ""
    sensitivity: str = ""
    visibility: str = ""
    pinned: bool | None = None
    portable: bool | None = None
    preferred_name: str | None = None
    avoided_names: list[str] | None = None
    address_scope: str = ""

    @classmethod
    def from_arguments(cls, arguments: dict[str, Any]) -> _MemoryUpdateRequest:
        """Build a typed update request from provider keyword arguments."""
        return cls(
            item_id=str(arguments.get("item_id", "")),
            content=str(arguments.get("content", "")),
            title=str(arguments.get("title", "")),
            kind=str(arguments.get("kind", "")),
            audience=str(arguments.get("audience", "")),
            target_scope_type=str(arguments.get("target_scope_type", "")),
            target_scope_id=str(arguments.get("target_scope_id", "")),
            sensitivity=str(arguments.get("sensitivity", "")),
            visibility=str(arguments.get("visibility", "")),
            pinned=arguments.get("pinned"),
            portable=arguments.get("portable"),
            preferred_name=arguments.get("preferred_name"),
            avoided_names=arguments.get("avoided_names"),
            address_scope=str(arguments.get("address_scope", "")),
        )


class MemoryTools:
    """Define and execute durable-memory operations."""

    def __init__(self, api: BotAPI) -> None:
        self._api = api

    def definitions(self) -> tuple[PluginToolDefinition, ...]:
        """Return memory tools exposed to the model."""
        return (
            PluginToolDefinition(
                name="memory_read",
                description=(
                    "Recall durable memory visible to the current chat using keyword "
                    "and configured semantic search. Call this when prior preferences, "
                    "names, shared experiences or decisions matter. Use this before "
                    "relying on older recalled facts: names, preferences and decisions "
                    "may have newer versions even when an earlier answer is in context. "
                    "Returned structured entries include item ids for memory_update "
                    "or memory_get."
                ),
                parameters=_READ_PARAMETERS,
                handler=self.read,
                parallel_safe=True,
            ),
            PluginToolDefinition(
                name="memory_write",
                description=(
                    "Create one structured durable memory. Use only for stable "
                    "preferences, facts, tasks, decisions, procedures, warnings, "
                    "or explicit requests to remember. Audience defaults to the "
                    "current identity/chat; global is exceptional and must apply "
                    "intentionally across every chat and user."
                ),
                parameters=_WRITE_PARAMETERS,
                handler=self.write,
            ),
            self._update_definition(),
            PluginToolDefinition(
                name="memory_get",
                description="Read remembered item IDs and their visible related, conflicting or newer entries. Old versions remain readable. Links never grant access to private memories.",
                parameters={
                    "type": "object",
                    "properties": {
                        "item_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 20,
                        },
                        "include_related": {"type": "boolean"},
                    },
                    "required": ["item_ids"],
                    "additionalProperties": False,
                },
                handler=self.get,
                parallel_safe=True,
            ),
        )

    def _update_definition(self) -> PluginToolDefinition:
        can_reassign = bool(os.environ.get("NAHIDA_MEMORY_REASSIGN"))
        description = (
            "Replace a visible structured memory item when its content or scope is "
            "outdated or incorrect. This creates a replacement with provenance and "
            "keeps the old item readable. Only an operator can archive memory. "
            "Changing audience to 'global' requires the "
            "sensitivity to be 'public'. Do not use merely to rephrase correct memory."
        )
        properties = dict(_UPDATE_PROPERTIES)
        if can_reassign:
            description = (
                "Replace a visible structured memory item when its content or scope "
                "is outdated or incorrect. This creates a replacement with provenance "
                "and keeps the old item readable. Changing audience to 'global' requires "
                "the sensitivity to be 'public'. You may also reassign an item to any "
                "person, account, or chat scope via "
                "target_scope_type+target_scope_id. Do not use merely to rephrase "
                "correct memory."
            )
            properties.update(
                {
                    "target_scope_type": {
                        "type": "string",
                        "enum": ["chat", "person", "account"],
                        "description": (
                            "Reassign to a specific scope type. Use with "
                            "target_scope_id. Overrides audience when both are given."
                        ),
                    },
                    "target_scope_id": {
                        "type": "string",
                        "description": (
                            "Target scope id (e.g. person id, chat key). Required "
                            "when target_scope_type is set."
                        ),
                    },
                }
            )
        return PluginToolDefinition(
            name="memory_update",
            description=description,
            parameters={
                "type": "object",
                "properties": properties,
                "required": ["item_id", "content"],
                "additionalProperties": False,
            },
            handler=self.update,
        )

    async def read(
        self,
        query: str = "",
        max_length: int = 10000,
        category: str = "",
        subject_account_key: str = "",
        preference_key: str = "",
    ) -> str:
        """Read attributed durable memory through the shared retrieval policy."""
        _logger.debug("tool.memory_read", query=query)
        if subject_account_key and not category:
            category = "person"
        if preference_key == "address":
            category = "person"
        structured = (
            await self._api.memory_browse(
                category,
                query,
                limit=20,
                account_key=subject_account_key,
                **({"preference_key": preference_key} if preference_key else {}),
            )
            if category
            else await self._api.memory_search(query, limit=20)
        )
        max_chars = min(max(max_length, 1), MAX_TOOL_READ_CHARS)
        from nahida_bot.agent.memory.rendering import format_memory_items, item_from_ref

        return format_memory_items(
            [item_from_ref(item) for item in structured], max_chars=max_chars
        )

    async def get(self, item_ids: list[str], include_related: bool = True) -> str:
        return self.format_refs(
            await self._api.memory_get(item_ids[:20], include_related=include_related)
        )

    async def write(
        self,
        content: str,
        title: str = "",
        kind: str = "fact",
        audience: str = "current",
        sensitivity: str = "public",
        visibility: str = "",
        pinned: bool = False,
        portable: bool = True,
        subject: str = "unknown",
        subject_account_key: str = "",
        evidence_turn_ids: list[int] | None = None,
        relationship_accounts: list[str] | None = None,
        preference_key: str = "",
        preferred_name: str = "",
        avoided_names: list[str] | None = None,
        address_scope: str = "chat",
    ) -> str:
        """Create one durable-memory item after policy validation."""
        if (
            preference_key == "address"
            and subject == "unknown"
            and not subject_account_key
        ):
            subject = "current_sender"
        _logger.debug(
            "tool.memory_write",
            kind=kind,
            audience=audience,
            sensitivity=sensitivity,
            visibility=visibility,
            pinned=pinned,
            portable=portable,
        )
        error = validate_memory_content(content)
        if error is not None:
            return ToolFailure("memory_write_rejected", error)
        if kind not in _VALID_KINDS:
            return ToolFailure("memory_write_rejected", "Error: invalid memory kind.")
        if audience not in _VALID_AUDIENCES:
            return ToolFailure(
                "memory_write_rejected", "Error: audience must be current or global."
            )
        if sensitivity not in _VALID_SENSITIVITIES:
            return ToolFailure(
                "memory_write_rejected", "Error: invalid memory sensitivity."
            )
        if visibility and visibility not in _VALID_VISIBILITIES:
            return ToolFailure(
                "memory_write_rejected", "Error: invalid memory visibility."
            )
        if (
            kind == "summary"
            or sensitivity != "public"
            or not portable
            or visibility in {"secret", "private_person", "chat_local"}
        ):
            audience = "current"
        try:
            write_meta: dict[str, Any] = {
                "source": "memory_tool",
                "kind": kind,
                "audience": audience,
                "sensitivity": sensitivity,
                "portable": portable,
                "pinned": bool(pinned),
                "subject": subject,
                "subject_account_key": subject_account_key,
                "evidence_turn_ids": evidence_turn_ids,
                "relationship_accounts": relationship_accounts,
                **(
                    {
                        "preference_key": preference_key,
                        "preferred_name": preferred_name,
                        "avoided_names": avoided_names or [],
                        "address_scope": address_scope,
                    }
                    if preference_key
                    else {}
                ),
            }
            if visibility:
                write_meta["visibility"] = visibility
            item_id = await self._api.memory_store(
                title,
                content,
                metadata=write_meta,
            )
        except ValueError as exc:
            _logger.warning("tool.memory_write_failed", error=str(exc))
            return ToolFailure(
                "memory_write_rejected",
                "Memory validation failed. Check the subject and evidence_turn_ids. "
                "Use read_chat_history for original user turn IDs in this chat. "
                "Do not invent evidence or drop required citations.",
            )
        except Exception as exc:
            _logger.warning("tool.memory_write_failed", error_type=type(exc).__name__)
            return ToolFailure(
                "memory_write_failed", "Error: failed to store durable memory."
            )
        if not item_id:
            return ToolFailure(
                "memory_write_unconfirmed",
                "No memory ID was returned. Check the stored state before trying again.",
            )
        return f"Memory stored: {item_id}"

    async def update(self, **arguments: Any) -> str:
        """Replace one visible durable-memory item."""
        request = _MemoryUpdateRequest.from_arguments(arguments)
        validation_error = self._validate_update(request)
        if validation_error:
            return ToolFailure("memory_update_rejected", validation_error)
        metadata = self._update_metadata(request)
        try:
            replacement_id = await self._api.memory_update(
                request.item_id,
                request.content,
                key=request.title,
                metadata=metadata,
            )
        except Exception as exc:
            _logger.warning(
                "tool.memory_update_failed",
                item_id=request.item_id,
                error=str(exc),
            )
            return ToolFailure(
                "memory_update_failed", "Error: failed to update durable memory."
            )
        if not replacement_id:
            return ToolFailure(
                "memory_update_unconfirmed",
                "Error: memory item is missing, inaccessible, or could not be updated.",
            )
        return f"Memory amendment stored: {replacement_id}; original {request.item_id} preserved. Use memory_get to inspect update/conflict links."

    @staticmethod
    def _validate_update(request: _MemoryUpdateRequest) -> str | None:
        error = validate_memory_content(request.content)
        if error is not None:
            return error
        if request.kind and request.kind not in _VALID_KINDS:
            return "Error: invalid memory kind."
        if request.audience and request.audience not in _VALID_AUDIENCES:
            return "Error: audience must be current or global."
        if (
            request.target_scope_type
            and request.target_scope_type not in _VALID_SCOPE_TYPES
        ):
            return "Error: target_scope_type must be chat, person, or account."
        if (
            request.target_scope_type or request.target_scope_id
        ) and not os.environ.get("NAHIDA_MEMORY_REASSIGN"):
            return (
                "Error: reassigning memory to an arbitrary scope requires "
                "NAHIDA_MEMORY_REASSIGN=1."
            )
        if request.target_scope_type and not request.target_scope_id:
            return "Error: target_scope_id is required when target_scope_type is set."
        if request.sensitivity and request.sensitivity not in _VALID_SENSITIVITIES:
            return "Error: invalid memory sensitivity."
        if request.visibility and request.visibility not in _VALID_VISIBILITIES:
            return "Error: invalid memory visibility."
        return None

    @staticmethod
    def _update_metadata(request: _MemoryUpdateRequest) -> dict[str, Any]:
        metadata: dict[str, Any] = {"update_reason": "bot_memory_tool"}
        if request.kind:
            metadata["kind"] = request.kind
        if request.audience:
            metadata["audience"] = request.audience
        if request.target_scope_type:
            metadata["target_scope_type"] = request.target_scope_type
            metadata["target_scope_id"] = request.target_scope_id
        if request.sensitivity:
            metadata["sensitivity"] = request.sensitivity
        if request.visibility:
            metadata["visibility"] = request.visibility
        if request.pinned is not None:
            metadata["pinned"] = bool(request.pinned)
        if request.portable is not None:
            metadata["portable"] = request.portable
        if request.preferred_name is not None:
            metadata["preferred_name"] = request.preferred_name
        if request.avoided_names is not None:
            metadata["avoided_names"] = request.avoided_names
        if request.address_scope:
            metadata["address_scope"] = request.address_scope
        return metadata

    async def archive(self, item_id: str, reason: str) -> str:
        """Archive one visible durable-memory item."""
        try:
            archived = await self._api.memory_archive(item_id)
        except Exception as exc:
            _logger.warning(
                "tool.memory_archive_failed", item_id=item_id, error=str(exc)
            )
            return "Error: failed to archive durable memory."
        if not archived:
            return "Error: memory item is missing, inaccessible, or already archived."
        _logger.info("tool.memory_archived", item_id=item_id, reason=reason)
        return f"Memory archived: {item_id}"

    @staticmethod
    def format_refs(results: list[Any]) -> str:
        """Preserve the same attribution as automatic recall."""
        from nahida_bot.agent.memory.rendering import format_memory_items, item_from_ref

        return format_memory_items([item_from_ref(item) for item in results])
