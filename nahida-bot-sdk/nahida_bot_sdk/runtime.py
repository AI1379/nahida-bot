"""Optional host lifecycle helpers. The SDK never imports a native extension."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar, cast

_T = TypeVar("_T")


def background_task(
    api: Any, coro: Coroutine[Any, Any, _T], *, name: str | None = None
) -> asyncio.Task[_T]:
    """Run plugin-owned work after publication, detached from request identity."""
    factory = getattr(type(api), "create_background_task", None)
    if factory is not None:
        return cast(asyncio.Task[_T], factory(api, coro, name=name))
    return asyncio.create_task(coro, name=name, context=contextvars.Context())


def after_activation(api: Any, callback: Callable[[], None]) -> None:
    """Defer a synchronous consumer start until all handlers are reachable."""
    defer = getattr(type(api), "defer_until_active", None)
    if defer is not None:
        defer(api, callback)
    else:
        callback()


async def start_consumer(
    api: Any, start: Callable[[], Coroutine[Any, Any, None]]
) -> None:
    """Launch a coroutine-based consumer after its plugin was admitted."""
    if getattr(type(api), "create_background_task", None) is None:
        await start()
    else:
        background_task(api, start())
