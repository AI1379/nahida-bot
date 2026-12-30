"""Exact, subject-bound forms of address; aliases never establish identity."""

from __future__ import annotations

from typing import Any

from nahida_bot.agent.memory.attribution import MemoryAttribution
from nahida_bot.agent.memory.models import MemoryItem


def normalize_address_preference(
    values: dict[str, Any],
    attribution: MemoryAttribution,
    confirmed_accounts: list[str] | None = None,
) -> bool:
    if values.get("relation") == "alias":
        values.setdefault("preference_key", "address")
        values.setdefault("preferred_name", values.get("alias", ""))
        values.setdefault("address_scope", "chat")
    if values.get("preference_key") != "address":
        return False
    name, avoided = _address_names(values)
    _require_self_evidence(attribution, confirmed_accounts or [])
    address_scope = values.get("address_scope", "chat")
    if address_scope not in {"chat", "person"}:
        raise ValueError("address_scope must be chat or person")
    values.update(
        preferred_name=name, avoided_names=avoided, address_scope=address_scope
    )
    if values.get("relation") == "alias":
        values["alias"] = name
    if address_scope == "chat":
        values["portable"] = False
    return True


def _address_names(values: dict[str, Any]) -> tuple[str, list[str]]:
    name = values.get("preferred_name", "")
    avoided = values.get("avoided_names", [])
    if not isinstance(name, str) or len(name.strip()) > 40:
        raise ValueError("preferred name must be at most 40 characters")
    if (
        not isinstance(avoided, list)
        or len(avoided) > 10
        or any(
            not isinstance(value, str) or not 0 < len(value.strip()) <= 40
            for value in avoided
        )
    ):
        raise ValueError("avoided names must be a list of up to ten short names")
    name = name.strip()
    avoided = list(dict.fromkeys(value.strip() for value in avoided))
    if not name and not avoided:
        raise ValueError("an address preference needs a preferred or avoided name")
    if name and name in avoided:
        raise ValueError("a preferred name cannot also be an avoided name")
    return name, avoided


def _require_self_evidence(
    attribution: MemoryAttribution, confirmed_accounts: list[str]
) -> None:
    from nahida_bot.agent.memory.attribution import is_human_evidence

    subject = attribution.subject
    if subject.kind != "account" or not any(
        is_human_evidence(ref)
        and (ref.account_key == subject.id or ref.account_key in confirmed_accounts)
        for ref in attribution.evidence
    ):
        raise ValueError("address preferences require the subject's own user evidence")


def rank_address_preferences(
    items: list[MemoryItem], chat_key: str
) -> list[MemoryItem]:
    from nahida_bot.agent.memory.relations import annotate_visible_links

    superseded = {item.metadata.get("replaces_item_id") for item in items}
    ordered = sorted(
        items,
        key=lambda item: (
            item.item_id in superseded,
            item.scope_type != "chat" or item.scope_id != chat_key,
            -item.updated_at.timestamp(),
        ),
    )
    return annotate_visible_links(ordered)
