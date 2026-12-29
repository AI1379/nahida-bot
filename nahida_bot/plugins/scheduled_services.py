"""Constrain actor-less personal timers to persisted, owner-scoped work."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

type Read = Callable[[str], Awaitable[Any]]


def _today(args: dict[str, Any], timezone: str) -> bool:
    if args.keys() - {"date"}:
        return False
    try:
        day = datetime.now(ZoneInfo(timezone)).date().isoformat()
    except (ZoneInfoNotFoundError, TypeError, ValueError, OSError):
        return False
    # The caller supplied a private copy. Pin even omitted dates so the
    # target service cannot choose a different day in its own timezone.
    return args.setdefault("date", day) == day


async def _brief(
    read: Read,
    owner: str,
    prefix: str,
    sources: list[str],
    service: str,
    operation: str,
    args: dict[str, Any],
) -> bool:
    consent = await read(f"preferences:{prefix}")
    if not (
        isinstance(consent, dict)
        and consent.get("owner") == owner
        and isinstance(consent.get("preferences"), dict)
        and consent["preferences"].get("enabled") is True
    ):
        return False
    if operation == "today":
        return service in sources and _today(
            args, consent["preferences"].get("timezone", "Asia/Shanghai")
        )
    if (service, operation) != ("notification-router:notifications.v1", "submit"):
        return False
    key = args.get("key")
    if not isinstance(key, str) or not key.startswith(f"brief:{prefix}:"):
        return False
    snapshot = await read(key)
    return (
        isinstance(snapshot, dict)
        and snapshot.get("owner") == owner
        and snapshot.get("submitted") is False
        and key == f"brief:{prefix}:{snapshot.get('date')}"
        and snapshot.get("body") == args.get("body")
        and snapshot.get("expires_at") == args.get("expires_at")
        and args.get("title") == f"今日简报 · {snapshot.get('date')}"
    )


async def _notification(
    read: Read,
    owner: str,
    prefix: str,
    operation: str,
    args: dict[str, Any],
) -> bool:
    notification = args.get("notification_id")
    if not isinstance(notification, str) or not notification.startswith(prefix + ":"):
        return False
    record = await read(f"notification:{notification}")
    if not (
        isinstance(record, dict)
        and record.get("owner") == owner
        and record.get("id") == notification
        and record.get("status") in ("pending", "sending")
        and isinstance(record.get("request"), dict)
    ):
        return False
    request = record["request"]
    try:
        if datetime.fromisoformat(request["expires_at"]) <= datetime.now(UTC):
            return False
    except (TypeError, ValueError, KeyError):
        return False
    if operation == "endpoints":
        return True
    return (
        operation == "deliver"
        and record["status"] == "sending"
        and record.get("target") == f"desktop:{args.get('node_id')}"
        and request.get("title") == args.get("title")
        and request.get("body") == args.get("body")
    )


async def check_scheduled_service(
    read: Read,
    plugin_id: str,
    config: dict[str, Any],
    owner: str,
    service: str,
    operation: str,
    args: dict[str, Any],
) -> None:
    """Only bundled timers may request an explicit actor without a live caller."""
    prefix = sha256(owner.encode()).hexdigest()
    if plugin_id == "daily-brief":
        sources = config.get("sources", ["todo:tasks.v1"])
        if await _brief(read, owner, prefix, sources, service, operation, args):
            return
    if plugin_id == "notification-router" and service == "host.desktop:v1":
        if await _notification(read, owner, prefix, operation, args):
            return
    raise PermissionError("No active owner authorization for this scheduled operation")
