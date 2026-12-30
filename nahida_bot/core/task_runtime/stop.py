"""Read-only cancellation for a request that may have a separate work owner."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol


class StopSignal(Protocol):
    def is_set(self) -> bool: ...
    async def wait(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class _EitherStop:
    request: StopSignal
    work: asyncio.Event

    def is_set(self) -> bool:
        return self.request.is_set() or self.work.is_set()

    async def wait(self) -> bool:
        if self.is_set():
            return True
        waits = (
            asyncio.create_task(self.request.wait()),
            asyncio.create_task(self.work.wait()),
        )
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            return True
        finally:
            for task in waits:
                task.cancel()
            await asyncio.gather(*waits, return_exceptions=True)


def combine_stops(request: StopSignal | None, work: asyncio.Event) -> StopSignal:
    """Reuse the usual shared event. Never set or clear a caller's event."""
    if request is None or request is work:
        return work
    if isinstance(request, _EitherStop) and request.work is work:
        return request
    return _EitherStop(request, work)
