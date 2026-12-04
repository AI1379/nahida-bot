"""Bounded links between immutable memory versions, stored in existing metadata."""

from __future__ import annotations

from typing import Any
from dataclasses import replace

from nahida_bot.agent.memory.attribution import MemoryAttribution, item_subject
from nahida_bot.agent.memory.models import MemoryItem


def can_supersede(
    old: MemoryItem, new: MemoryItem, confirmed_accounts: list[str] | None = None
) -> bool:
    """A third-party report cannot silently replace a person's own statement."""
    subject = item_subject(old)
    if subject != item_subject(new):
        return False
    if subject.kind not in {"account", "person"}:
        return True
    old_authors = {
        ref.account_key
        for ref in MemoryAttribution.parse(old.metadata).evidence
        if ref.role == "user" and ref.account_key
    }
    new_authors = {
        ref.account_key
        for ref in MemoryAttribution.parse(new.metadata).evidence
        if ref.role == "user" and ref.account_key
    }
    if subject.id in new_authors or new_authors.intersection(confirmed_accounts or []):
        return True
    return subject.id not in old_authors and bool(old_authors.intersection(new_authors))


def item_links(metadata: dict[str, Any]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    previous = metadata.get("replaces_item_id")
    if isinstance(previous, str) and previous:
        result["supersedes"] = [previous]
    for field, relation in (
        ("related_item_ids", "related_to"),
        ("conflicts_with_item_ids", "conflicts_with"),
    ):
        values = metadata.get(field)
        if isinstance(values, list):
            result[relation] = list(
                dict.fromkeys(v for v in values if isinstance(v, str) and v)
            )[:5]
    return result


def annotate_visible_links(items: list[MemoryItem]) -> list[MemoryItem]:
    by_id = {item.item_id: item for item in items}
    successors: dict[str, list[str]] = {}
    for item in by_id.values():
        previous = item.metadata.get("replaces_item_id")
        if previous in by_id:
            successors.setdefault(previous, []).append(item.item_id)
    result = []
    for item in by_id.values():
        links = _visible_links(item, set(by_id))
        if item.item_id in successors:
            links["superseded_by"] = successors[item.item_id]
        result.append(replace(item, metadata={**item.metadata, "visible_links": links}))
    return result


def _visible_links(item: MemoryItem, visible: set[str]) -> dict[str, list[str]]:
    links = {
        relation: [target for target in targets if target in visible]
        for relation, targets in item_links(item.metadata).items()
    }
    return {relation: targets for relation, targets in links.items() if targets}
