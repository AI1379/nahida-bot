"""Single-source-of-truth 4-value visibility model for V3 durable memory.

Replaces the overlapping ``scope × audience × sensitivity × sensitivity_source ×
portable × soft_scope × address_scope`` matrix with one closed 4-value enum:

- ``secret``: visible ONLY in ``origin_chat_id`` (explicit secret / private promise;
  never follows cross-channel Person links).
- ``private_person``: visible ONLY in 1:1 private chats with the subject person
  (including confirmed cross-channel accounts); never visible in groups, and
  third-party private notes never leak to the subject's separate DM.
- ``chat_local``: visible ONLY in ``origin_chat_id`` (group nicknames, local jokes,
  chat-scoped conventions, non-portable facts).
- ``shared``: visible across chats (public, portable facts, preferences,
  relationships, and bot/world experience).

Every read surface (semantic search, catalog browse, get-by-ID, working profile,
and social memory) shares the exact same SQL predicate and Python guard from
this module so visibility decisions cannot diverge across paths.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

MemoryVisibility = Literal["secret", "private_person", "chat_local", "shared"]
TrustTier = Literal["direct", "reported", "operator"]

VALID_VISIBILITIES: frozenset[str] = frozenset(
    {"secret", "private_person", "chat_local", "shared"}
)
VALID_TRUST_TIERS: frozenset[str] = frozenset({"direct", "reported", "operator"})
VALID_ABOUT_TYPES: frozenset[str] = frozenset(
    {"bot", "environment", "account", "person", "chat", "relationship", "unknown"}
)


def normalize_visibility(
    value: object, *, default: MemoryVisibility = "shared"
) -> MemoryVisibility:
    text = str(value or "").strip().casefold()
    if text == "secret":
        return "secret"
    if text == "private_person":
        return "private_person"
    if text == "chat_local":
        return "chat_local"
    if text == "shared":
        return "shared"
    return default


def normalize_trust_tier(
    value: object, *, default: TrustTier = "reported"
) -> TrustTier:
    text = str(value or "").strip().casefold()
    if text == "direct":
        return "direct"
    if text == "operator":
        return "operator"
    if text == "reported":
        return "reported"
    return default


def normalize_about_type(value: object) -> str:
    text = str(value or "").strip().casefold()
    if text == "world":
        return "environment"
    if text in VALID_ABOUT_TYPES:
        return text
    return "unknown"


def derive_trust_tier(
    *,
    source: str = "",
    confidence_basis: str = "",
) -> TrustTier:
    if source == "webui" or confidence_basis == "operator_assessment":
        return "operator"
    if confidence_basis in {"self_report", "recorded_evidence"}:
        return "direct"
    return "reported"


def derive_origin_chat_id(
    *,
    explicit_origin: str = "",
    scope_type: str = "",
    scope_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> str:
    """Resolve the single originating chat key for a memory item, if any."""
    if explicit_origin.strip():
        return explicit_origin.strip()
    if scope_type == "chat" and scope_id.strip():
        return scope_id.strip()
    if isinstance(metadata, dict):
        ctx_chat = str(metadata.get("context_chat_id") or "").strip()
        if ctx_chat:
            return ctx_chat
        attribution = metadata.get("attribution")
        if isinstance(attribution, dict):
            evidence = attribution.get("evidence")
            if isinstance(evidence, (list, tuple)):
                chat_ids = {
                    str(ref.get("chat_id") or "").strip()
                    for ref in evidence
                    if isinstance(ref, dict) and str(ref.get("chat_id") or "").strip()
                }
                if len(chat_ids) == 1:
                    return next(iter(chat_ids))
    return ""


def derive_about(
    *,
    explicit_type: str = "",
    explicit_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve ``(about_type, about_id)`` from explicit fields or attribution metadata."""
    normalized = normalize_about_type(explicit_type)
    if normalized != "unknown":
        return normalized, str(explicit_id or "").strip()
    if not isinstance(metadata, dict):
        return "unknown", ""
    attribution = metadata.get("attribution")
    if isinstance(attribution, dict):
        subject = attribution.get("subject")
        if isinstance(subject, dict):
            kind = normalize_about_type(subject.get("kind"))
            if kind == "relationship":
                members = subject.get("members")
                if isinstance(members, (list, tuple)):
                    keys = sorted(
                        f"{normalize_about_type(m.get('kind'))}:{str(m.get('id') or '').strip()}"
                        for m in members
                        if isinstance(m, dict) and str(m.get("id") or "").strip()
                    )
                    if keys:
                        return "relationship", ",".join(keys)
            elif kind != "unknown":
                return kind, str(subject.get("id") or "").strip()
    if metadata.get("relation") == "alias":
        person_id = str(metadata.get("subject_person_id") or "").strip()
        if person_id:
            return "person", person_id
        account_key = str(metadata.get("subject_account_key") or "").strip()
        if account_key:
            return "account", account_key
    return "unknown", ""


def derive_visibility(
    *,
    explicit_visibility: object = None,
    scope_type: str = "",
    scope_id: str = "",
    sensitivity: str = "public",
    portable: bool = True,
    audience: str = "current",
    origin_chat_id: str = "",
    relation: str = "",
    address_scope: str = "",
) -> MemoryVisibility:
    """Resolve one canonical 4-value visibility from explicit or legacy inputs."""
    del audience  # Legacy audience maps via scope/sensitivity/portable.
    explicit = str(explicit_visibility or "").strip().casefold()
    if (
        explicit == "secret"
        or sensitivity == "secret_like"
        or (scope_type == "global" and sensitivity != "public")
    ):
        return "secret"
    if (
        explicit == "chat_local"
        or not portable
        or relation == "alias"
        or address_scope == "chat"
    ):
        return "chat_local"
    if explicit == "private_person":
        return "private_person"
    if sensitivity == "private":
        chat_ref = origin_chat_id or (scope_id if scope_type == "chat" else "")
        if scope_type == "chat" and ":group:" in chat_ref:
            return "chat_local"
        return "private_person"
    return "shared"


def legacy_fields_for_visibility(
    visibility: MemoryVisibility,
) -> tuple[str, bool]:
    """Map V3 visibility to legacy ``(sensitivity, portable)`` for compatibility."""
    if visibility == "secret":
        return "secret_like", False
    if visibility == "private_person":
        return "private", True
    if visibility == "chat_local":
        return "public", False
    return "public", True


@dataclass(frozen=True, slots=True)
class MemoryViewer:
    """Authenticated audience for one memory read."""

    chat_id: str = ""
    is_private: bool = False
    person_id: str = ""
    account_keys: tuple[str, ...] = ()
    allow_cross_chat_shared: bool = True
    automatic: bool = False

    @property
    def all_identity_ids(self) -> tuple[str, ...]:
        ids: list[str] = []
        if self.person_id:
            ids.append(self.person_id)
        for key in self.account_keys:
            if key and key not in ids:
                ids.append(key)
        return tuple(ids)


def _in_scope_sql(viewer: MemoryViewer, p: str) -> tuple[str, list[Any]]:
    checks: list[str] = [f"{p}scope_type = 'global'"]
    params: list[Any] = []
    if viewer.chat_id:
        checks.append(
            f"({p}origin_chat_id = ? OR ({p}origin_chat_id = '' AND {p}scope_type = 'chat' AND {p}scope_id = ?))"
        )
        params.extend((viewer.chat_id, viewer.chat_id))
    if viewer.is_private and viewer.all_identity_ids:
        placeholders = ",".join("?" for _ in viewer.all_identity_ids)
        checks.append(
            f"({p}scope_type IN ('person', 'account') AND {p}scope_id IN ({placeholders}))"
        )
        params.extend(viewer.all_identity_ids)
    return "(" + " OR ".join(checks) + ")", params


def build_visibility_sql(
    viewer: MemoryViewer,
    *,
    table_alias: str = "",
) -> tuple[str, list[Any]]:
    """Return ``(sql_predicate, params)`` enforcing the 4-value visibility contract.

    Always applied BEFORE ``LIMIT`` at the SQL layer so restricted items can
    never leak or starve authorized results.
    """
    p = f"{table_alias}." if table_alias else ""
    branches: list[str] = []
    params: list[Any] = []

    # 1. shared branch
    if viewer.allow_cross_chat_shared:
        if viewer.automatic:
            in_scope_sql, in_scope_params = _in_scope_sql(viewer, p)
            branches.append(
                f"({p}visibility = 'shared' AND ({p}about_type != 'unknown' OR {in_scope_sql}))"
            )
            params.extend(in_scope_params)
        else:
            branches.append(f"{p}visibility = 'shared'")
    else:
        in_scope_sql, in_scope_params = _in_scope_sql(viewer, p)
        branches.append(f"({p}visibility = 'shared' AND {in_scope_sql})")
        params.extend(in_scope_params)

    # 2. chat_local & secret branch — strictly bound to origin_chat_id
    if viewer.chat_id:
        branches.append(
            f"({p}visibility IN ('chat_local', 'secret') AND ("
            f"{p}origin_chat_id = ? OR ({p}origin_chat_id = '' AND {p}scope_type = 'chat' AND {p}scope_id = ?)"
            "))"
        )
        params.extend((viewer.chat_id, viewer.chat_id))

    # 3. private_person branch — strictly 1:1 private chats for that person
    if viewer.is_private:
        private_checks: list[str] = []
        identity_ids = viewer.all_identity_ids
        if viewer.chat_id:
            private_checks.append(
                f"({p}origin_chat_id = ? OR ({p}origin_chat_id = '' AND {p}scope_type = 'chat' AND {p}scope_id = ?))"
            )
            params.extend((viewer.chat_id, viewer.chat_id))
        if identity_ids:
            placeholders = ",".join("?" for _ in identity_ids)
            private_checks.append(
                f"({p}scope_type IN ('person', 'account') AND {p}scope_id IN ({placeholders}))"
            )
            params.extend(identity_ids)
            private_checks.append(
                f"({p}about_id IN ({placeholders}) AND {p}trust_tier IN ('direct', 'operator'))"
            )
            params.extend(identity_ids)
        if private_checks:
            branches.append(
                f"({p}visibility = 'private_person' AND ({' OR '.join(private_checks)}))"
            )

    return "(" + " OR ".join(branches) + ")", params


def _item_in_scope(item: Any, viewer: MemoryViewer) -> bool:
    scope_type = str(getattr(item, "scope_type", "") or "")
    scope_id = str(getattr(item, "scope_id", "") or "")
    origin_chat_id = str(getattr(item, "origin_chat_id", "") or "")
    if scope_type == "global":
        return True
    if viewer.chat_id and (
        origin_chat_id == viewer.chat_id
        or (not origin_chat_id and scope_type == "chat" and scope_id == viewer.chat_id)
    ):
        return True
    if (
        viewer.is_private
        and scope_type in {"person", "account"}
        and scope_id in set(viewer.all_identity_ids)
    ):
        return True
    return False


def item_visible_to_viewer(item: Any, viewer: MemoryViewer) -> bool:
    """Python mirror of :func:`build_visibility_sql` for post-fetch/in-memory checks."""
    visibility = normalize_visibility(getattr(item, "visibility", "shared"))
    scope_type = str(getattr(item, "scope_type", "") or "")
    scope_id = str(getattr(item, "scope_id", "") or "")
    origin_chat_id = str(getattr(item, "origin_chat_id", "") or "")
    effective_origin = origin_chat_id or (scope_id if scope_type == "chat" else "")
    about_type = normalize_about_type(getattr(item, "about_type", "unknown"))
    about_id = str(getattr(item, "about_id", "") or "")
    trust_tier = normalize_trust_tier(getattr(item, "trust_tier", "reported"))

    if visibility == "shared":
        if viewer.allow_cross_chat_shared:
            if viewer.automatic:
                return about_type != "unknown" or _item_in_scope(item, viewer)
            return True
        return _item_in_scope(item, viewer)

    if visibility in {"chat_local", "secret"}:
        return bool(viewer.chat_id) and effective_origin == viewer.chat_id

    if visibility == "private_person":
        if not viewer.is_private:
            return False
        if viewer.chat_id and effective_origin == viewer.chat_id:
            return True
        identities = set(viewer.all_identity_ids)
        if scope_type in {"person", "account"} and scope_id in identities:
            return True
        if about_id and about_id in identities and trust_tier in {"direct", "operator"}:
            return True
        return False

    return False
