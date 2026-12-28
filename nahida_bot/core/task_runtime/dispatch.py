"""Run the final admission check on the task that enters a handler."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any

type Admission = Callable[[], AbstractContextManager[None]]


@dataclass(frozen=True, slots=True)
class ScheduledHandler:
    """A trusted host adapter, not a keyword parameter a tool can override."""

    invoke: Callable[[Admission, tuple[Any, ...], dict[str, Any]], Awaitable[Any]]

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return await self.invoke(nullcontext, args, kwargs)


async def dispatch_guarded(
    handler: Callable[..., Any], admit: Admission, /, *args: Any, **kwargs: Any
) -> Any:
    if isinstance(handler, ScheduledHandler):
        return await handler.invoke(admit, args, kwargs)
    with admit():
        return await handler(*args, **kwargs)
