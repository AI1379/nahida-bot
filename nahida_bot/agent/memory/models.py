"""Memory data models: ConversationTurn and MemoryRecord."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from nahida_bot.agent.memory.visibility import (
    MemoryVisibility,
    TrustTier,
)

# Canonical sensitivity domain (legacy compatibility; V3 visibility is the
# primary disclosure boundary in ``nahida_bot.agent.memory.visibility``).
Sensitivity = Literal["public", "private", "secret_like"]
SensitivitySource = Literal["default", "dream", "explicit"]

# Public dialogue rows, including replies persisted before channel acknowledgements.
GROUP_DIALOGUE_SOURCES = (
    "user_input",
    "proactive_join",
    "group_delivery",
    "agent_response",
    "agent",
)


def normalize_sensitivity(value: object) -> Sensitivity:
    """Coerce an arbitrary value to a canonical ``Sensitivity``.

    Falls back to the soft ``public`` baseline on anything unrecognized
    (typos, wrong casing, None) rather than rejecting the write — the
    soft-scope model is fail-open on the public baseline, never fail-closed
    into a restricted tag. Explicit ``if`` branches (rather than a membership
    check) so each return is a literal ``Sensitivity`` and no ``type: ignore``
    is needed.
    """
    text = str(value).strip().casefold()
    if text == "private":
        return "private"
    if text == "secret_like":
        return "secret_like"
    return "public"


def normalize_sensitivity_source(value: object) -> SensitivitySource:
    """Coerce an arbitrary value to a canonical ``SensitivitySource``.

    Falls back to ``default`` on anything unrecognized.
    """
    text = str(value).strip().casefold()
    if text == "dream":
        return "dream"
    if text == "explicit":
        return "explicit"
    return "default"


@dataclass(slots=True, frozen=True)
class ConversationTurn:
    """A single turn in a conversation, used for memory persistence."""

    role: str
    content: str
    source: str = ""
    metadata: dict[str, Any] | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(slots=True, frozen=True)
class MemoryRecord:
    """A stored memory entry retrieved from the memory store."""

    turn_id: int
    session_id: str
    turn: ConversationTurn
    keywords: list[str] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class MemoryItem:
    """A durable structured memory item."""

    item_id: str
    scope_type: str
    scope_id: str
    kind: str
    title: str
    content: str
    status: str = "active"
    confidence: float = 1.0
    importance: float = 0.5
    sensitivity: Sensitivity = "public"
    # Provenance of the sensitivity value: "default" (system default, soft /
    # recallable), "dream" (consolidation classified it restricted), "explicit"
    # (chat partner requested restriction). The soft-scope retrieval filter
    # excludes restricted items (private/secret_like) from cross-scope recall;
    # only dream/explicit items are truly restricted, so the backfill script
    # reinterprets legacy "default private" rows as public.
    sensitivity_source: SensitivitySource = "default"
    source: str = "plugin"
    evidence: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    score: float = 0.0
    parent_id: str = ""
    root_id: str = ""
    node_type: str = "leaf"
    path: str = ""
    source_id: str = ""
    # V3 converged memory fields (schema 034).
    visibility: MemoryVisibility = "shared"
    about_type: str = "unknown"
    about_id: str = ""
    origin_chat_id: str = ""
    trust_tier: TrustTier = "reported"
    pinned: bool = False


@dataclass(slots=True, frozen=True)
class MemoryEmbedding:
    """Persisted embedding for one durable memory item."""

    embedding_id: str
    item_id: str
    provider_id: str
    model: str
    dimensions: int
    content_hash: str
    embedding: list[float]
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(slots=True, frozen=True)
class MemoryCandidate:
    """Candidate memory extracted during consolidation."""

    candidate_id: str
    scope_type: str
    scope_id: str
    kind: str
    title: str
    content: str
    status: str = "pending"
    confidence: float = 0.5
    evidence: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(slots=True, frozen=True)
class SessionSummary:
    """Summary of a session for listing purposes."""

    session_id: str
    workspace_id: str | None
    created_at: str
    last_active_at: str
    turn_count: int
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class MemoryChanges:
    """Validated mutations prepared outside a storage transaction."""

    additions: list[MemoryItem] = field(default_factory=list)
    candidates: list[MemoryCandidate] = field(default_factory=list)
    archives: list[str] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class ConsolidationOutcome:
    status: Literal["applied", "deferred", "empty", "failed", "stale"]
    applied: int = 0
    last_turn_id: int = 0
    error: str = ""
