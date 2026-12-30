"""One pure policy for attribution, placement and visibility of memory writes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from nahida_bot.agent.memory.attribution import (
    EvidenceRef,
    MemoryAttribution,
)
from nahida_bot.agent.memory.models import (
    MemoryItem,
    Sensitivity,
    SensitivitySource,
    normalize_sensitivity,
)
from nahida_bot.agent.memory.portability import normalize_portable
from nahida_bot.agent.memory.scope import (
    MEMORY_KINDS,
    SCOPE_TYPE_CHAT,
    SCOPE_TYPE_GLOBAL,
)
from nahida_bot.agent.memory.visibility import (
    VALID_VISIBILITIES,
    derive_about,
    derive_origin_chat_id,
    derive_trust_tier,
    derive_visibility,
    legacy_fields_for_visibility,
    normalize_visibility,
)

if TYPE_CHECKING:
    from nahida_bot.core.context import SessionContext
    from nahida_bot.identity.policy import MemoryWriteRequest


def resolve_write_sensitivity(
    metadata: dict[str, Any],
) -> tuple[Sensitivity, SensitivitySource]:
    """Pop and validate ``sensitivity`` from a consumer write's metadata.

    Only an explicit RESTRICTION (``private``/``secret_like``) earns
    ``sensitivity_source='explicit'`` (explicit > dream). The soft ``public``
    baseline — whether omitted, explicitly passed, or a fallback for an
    unrecognized value — gets ``'default'`` provenance, matching the
    consolidation default so consumer writes and dreaming agree. The shared
    normalizer handles casing/typos so they can't defeat the SQL filter; an
    unrecognized value is a no-op (public/default) rather than a rejected write.
    """
    raw = metadata.pop("sensitivity", None)
    canonical = normalize_sensitivity(raw)
    if canonical in {"private", "secret_like"}:
        return canonical, "explicit"
    return "public", "default"


def prepare_memory_item(
    key: str,
    content: str,
    *,
    ctx: "SessionContext | None" = None,
    session_id: str = "",
    metadata: dict[str, Any] | None = None,
    write_request: MemoryWriteRequest | None = None,
) -> MemoryItem:
    """The shared write policy for tools, operators and consolidation."""
    from uuid import uuid4

    from nahida_bot.agent.memory.address_preferences import normalize_address_preference
    from nahida_bot.agent.memory.assessment import assess_write
    from nahida_bot.agent.memory.markdown import validate_memory_content
    from nahida_bot.identity.policy import (
        memory_write_request_from_context,
    )

    if error := validate_memory_content(content):
        raise ValueError(error)
    values = dict(metadata or {})
    kind = str(values.pop("kind", "fact")).strip().casefold()
    if kind not in MEMORY_KINDS:
        kind = "fact"

    raw_visibility = values.pop("visibility", None)
    explicit_visibility_str = str(raw_visibility or "").strip().casefold()
    has_explicit_visibility = explicit_visibility_str in VALID_VISIBILITIES
    pinned = bool(values.pop("pinned", False))
    explicit_origin = str(values.pop("origin_chat_id", "") or "").strip()

    if explicit_visibility_str and not has_explicit_visibility:
        raise ValueError("Invalid memory visibility")
    sensitivity, sensitivity_source = resolve_write_sensitivity(values)
    if "portable" in values:
        values["portable"] = normalize_portable(values["portable"], default=True)

    # When explicit V3 visibility is provided, keep legacy sensitivity/portable
    # coherent without ever downgrading an explicit secret_like restriction.
    if has_explicit_visibility:
        chosen_vis = normalize_visibility(explicit_visibility_str)
        if sensitivity == "secret_like" and chosen_vis != "secret":
            raise ValueError("secret_like memory requires secret visibility")
        if sensitivity == "private" and chosen_vis == "shared":
            raise ValueError("private memory cannot be shared")
        legacy_sens, legacy_portable = legacy_fields_for_visibility(chosen_vis)
        if sensitivity == "public" or chosen_vis == "secret":
            sensitivity = normalize_sensitivity(legacy_sens)
            if sensitivity in {"private", "secret_like"}:
                sensitivity_source = "explicit"
        if legacy_portable and values.get("portable") is False:
            raise ValueError(
                "non-portable memory requires chat_local or secret visibility"
            )
        values["portable"] = legacy_portable

    if values.pop("sensitivity_inferred", False) and sensitivity_source != "default":
        sensitivity_source = "dream"

    request = write_request or memory_write_request_from_context(ctx, session_id)
    attribution = _write_attribution(values, ctx, request)

    confirmed_accounts = values.pop("_subject_accounts", [])
    if normalize_address_preference(values, attribution, confirmed_accounts):
        kind = "preference"
        if ":private:" in request.chat_scope_id and sensitivity == "public":
            sensitivity, sensitivity_source = "private", "default"
        if (
            ":private:" in request.chat_scope_id
            and values.get("address_scope") == "person"
        ):
            values.update(scope_type="account", scope_id=attribution.subject.id)

    confidence = assess_write(values, attribution, kind, confirmed_accounts)
    values["attribution"] = attribution.to_dict()
    scope_type, scope_id = _resolve_scope(
        request, attribution, kind, sensitivity, values
    )
    values.pop("scope_type", None)
    values.pop("scope_id", None)
    values["audience"] = "global" if scope_type == SCOPE_TYPE_GLOBAL else "current"

    source = str(values.pop("source", "plugin"))
    origin_chat_id = derive_origin_chat_id(
        explicit_origin=explicit_origin or request.chat_scope_id,
        scope_type=scope_type,
        scope_id=scope_id,
        metadata=values,
    )
    about_type, about_id = derive_about(metadata=values)
    portable = normalize_portable(values.get("portable"), default=True)
    visibility = derive_visibility(
        explicit_visibility=explicit_visibility_str
        if has_explicit_visibility
        else None,
        scope_type=scope_type,
        scope_id=scope_id,
        sensitivity=sensitivity,
        portable=portable,
        audience=str(values.get("audience", "current")),
        origin_chat_id=origin_chat_id,
        relation=str(values.get("relation", "") or ""),
        address_scope=str(values.get("address_scope", "") or ""),
    )
    trust_tier = derive_trust_tier(
        source=source,
        confidence_basis=str(values.get("confidence_basis", "") or ""),
    )

    return MemoryItem(
        item_id=f"mem_{uuid4().hex}",
        title=key,
        content=content.strip(),
        scope_type=str(scope_type),
        scope_id=str(scope_id),
        kind=kind,
        source=source,
        confidence=confidence,
        importance=float(values.pop("importance", 0.5)),
        sensitivity=sensitivity,
        sensitivity_source=sensitivity_source,
        evidence=values.pop("evidence", None) or {},
        metadata=values,
        visibility=visibility,
        about_type=about_type,
        about_id=about_id,
        origin_chat_id=origin_chat_id,
        trust_tier=trust_tier,
        pinned=pinned,
    )


def _write_attribution(
    values: dict[str, Any], ctx: SessionContext | None, request: MemoryWriteRequest
) -> MemoryAttribution:
    attribution = MemoryAttribution.parse(values)
    selector = values.pop("subject", "unknown")
    if "attribution" not in values:
        from nahida_bot.agent.memory.subjects import tool_subject

        subject = tool_subject(
            selector,
            current_account=request.sender_account_key,
            chat_key=request.chat_scope_id,
        )
        attribution = MemoryAttribution(
            subject, (EvidenceRef.from_context(ctx),) if ctx else ()
        )
    return attribution


def _resolve_scope(
    request: MemoryWriteRequest,
    attribution: MemoryAttribution,
    kind: str,
    sensitivity: str,
    values: dict[str, Any],
) -> tuple[str, str]:
    from nahida_bot.identity.policy import (
        MemoryWriteRequest,
        resolve_memory_write_scope,
    )

    audience = str(values.get("audience", "current")).strip().casefold()
    portable = normalize_portable(values.get("portable"), default=True)
    # Originating speaker and factual subject are separate. Unknown or
    # third-party claims must never inherit the current speaker's Person.
    subject = attribution.subject
    own_subject = subject.kind == "account" and subject.id == request.sender_account_key
    subject_request = MemoryWriteRequest(
        chat_scope_id=request.chat_scope_id,
        person_id=request.person_id if own_subject else None,
        sender_account_key=subject.id if own_subject else "",
    )
    scope_type = values.get("scope_type")
    scope_id = values.get("scope_id")
    if not portable or sensitivity == "secret_like":
        if not request.chat_scope_id:
            if (
                sensitivity == "secret_like"
                and scope_type == SCOPE_TYPE_CHAT
                and scope_id
            ):
                return str(scope_type), str(scope_id)
            raise ValueError("context-bound memory requires a typed current chat")
        scope_type, scope_id = SCOPE_TYPE_CHAT, request.chat_scope_id
    elif (
        subject.kind in {"bot", "environment"}
        and audience == "global"
        and sensitivity == "public"
        and kind != "summary"
    ):
        scope_type, scope_id = SCOPE_TYPE_GLOBAL, "__global__"
    elif (
        scope_type is None
        or scope_id is None
        or (scope_type == SCOPE_TYPE_GLOBAL and sensitivity != "public")
    ):
        scope_type, scope_id = resolve_memory_write_scope(
            subject_request,
            kind,
            global_scope=audience == "global" and sensitivity == "public",
        )
    if (
        attribution.evidence
        and ":group:" in request.chat_scope_id
        and "scope_type" not in values
        and audience != "global"
    ):
        scope_type, scope_id = SCOPE_TYPE_CHAT, request.chat_scope_id
    if scope_type == SCOPE_TYPE_GLOBAL and sensitivity != "public":
        raise ValueError("restricted memory requires a typed current scope")
    return str(scope_type), str(scope_id)
