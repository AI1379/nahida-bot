"""Cooperative, per-session scheduling of model decisions.

Only a ready decision competes for the session. Tool batches run under their
own resource controls and wake their owner once, after all receipts arrive.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from time import perf_counter
from typing import Any, Generic, TypeVar
from uuid import uuid4

import structlog

from nahida_bot.core.performance.events import observe
from nahida_bot.core.task_runtime.attention import GroupAttention
from nahida_bot.core.task_runtime.stop import StopSignal, combine_stops

logger = structlog.get_logger(__name__)

# A tool's execution priority is independent of the sender's permissions.
group_tool_active: ContextVar[bool] = ContextVar("group_tool_active", default=False)


class Phase(StrEnum):
    PREPARING = "preparing"
    READY = "ready"
    DECIDING = "deciding"
    WAITING_TOOLS = "waiting_tools"
    DELIVERING = "delivering"
    FINISHED = "finished"


Event = TypeVar("Event")


class SliceDriver(Generic[Event]):
    """Run one transition per task, re-entering only on a completion event.

    Exactly one transition owns the work at any point. The stream consumer
    observes events; it never has to resume an AgentLoop to complete a tool.
    """

    def __init__(
        self,
        name: str,
        advance: Callable[[], Coroutine[Any, Any, tuple[list[Event], bool]]],
    ) -> None:
        self._name = name
        self._advance = advance
        self._events: asyncio.Queue[asyncio.Task[tuple[list[Event], bool]]] = (
            asyncio.Queue()
        )
        self._closed = False
        self._submit()

    def _submit(self) -> None:
        self._task = asyncio.create_task(self._advance(), name=self._name)
        self._task.add_done_callback(self._completed)

    def _completed(self, task: asyncio.Task[tuple[list[Event], bool]]) -> None:
        if self._closed or task is not self._task:
            return
        self._events.put_nowait(task)
        if not task.cancelled() and task.exception() is None and not task.result()[1]:
            self._submit()

    async def receive(self) -> tuple[list[Event], bool]:
        return (await self._events.get()).result()

    async def close(self) -> None:
        self._closed = True
        if not self._task.done():
            self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


@dataclass(slots=True, eq=False)
class WorkItem:
    lane: SessionLane
    owner: str
    message_ids: tuple[str, ...]
    stop: asyncio.Event
    proactive: bool = False
    key: str = field(default_factory=lambda: uuid4().hex[:10])
    phase: Phase = Phase.PREPARING
    decisions: int = 0
    invalidated: bool = False
    revision: int = 0
    changes: list[str] = field(default_factory=list)
    refresh: Callable[[], Awaitable[str]] | None = None
    refresh_version: int = 0
    background: str = ""
    scope: tuple[str | None, ...] = ()
    changed_at: float = field(default_factory=perf_counter)
    initial_ids: frozenset[str] = frozenset()
    update_ids: frozenset[str] = frozenset()
    focus_ids: frozenset[str] = frozenset()
    attention_ttl: float = 900
    attention_only: bool = False
    held: bool = False
    silent_stop: bool = False
    _lease: AsyncExitStack = field(default_factory=AsyncExitStack)

    @property
    def can_change(self) -> bool:
        return (
            not self.invalidated
            and not self.stop.is_set()
            and self.phase not in (Phase.DELIVERING, Phase.FINISHED)
        )

    async def acquire(self, stop: StopSignal | None = None) -> bool:
        return await self._lease.enter_async_context(
            self.lane.decision(self, stop=stop)
        )

    async def release(self) -> None:
        await self._lease.aclose()

    def amend(self, text: str, *, received: float | None = None) -> bool:
        if not self.can_change:
            return False
        if len(self.changes) >= 8 or len(text) > 2000:
            return False
        if not self.lane.accept_revision(self):
            return False
        self.changes.append(text)
        self.changed_at = received if received is not None else perf_counter()
        self.revision += 1
        return True

    async def public_updates(self) -> str:
        version = self.lane.version
        if self.refresh and self.refresh_version != version:
            self.background = await self.refresh()
            self.refresh_version = version
        return self.background


@dataclass(eq=False, slots=True)
class _Ticket:
    item: WorkItem
    ready: asyncio.Future[None]


class SessionLane:
    """One decision at a time, round-robin by sender and bounded foreground priority."""

    def __init__(self) -> None:
        self._fresh: dict[str, deque[_Ticket]] = {}
        self._resumes: deque[_Ticket] = deque()
        self._proactive: deque[_Ticket] = deque()
        self._holder: _Ticket | None = None
        self._last_owner: str | None = None
        self._burst = 0
        self.version = 0
        self.attention = GroupAttention()
        self.side_effects = asyncio.Lock()

    def accept_revision(self, item: WorkItem) -> bool:
        return True

    @property
    def queued(self) -> int:
        return (
            sum(len(q) for q in self._fresh.values())
            + len(self._resumes)
            + len(self._proactive)
        )

    def _next(self) -> _Ticket | None:
        if self._resumes and (self._burst >= 2 or not self._fresh):
            self._burst = 0
            return self._resumes.popleft()
        if self._fresh:
            owner = next(iter(self._fresh))
            if owner == self._last_owner and len(self._fresh) > 1:
                self._fresh[owner] = self._fresh.pop(owner)
                owner = next(iter(self._fresh))
            queue = self._fresh.pop(owner)
            ticket = queue.popleft()
            if queue:
                self._fresh[owner] = queue
            self._last_owner = owner
            self._burst = self._burst + 1 if self._resumes else 0
            return ticket
        if self._proactive:
            return self._proactive.popleft()
        return None

    def _dispatch(self) -> None:
        while self._holder is None and (ticket := self._next()) is not None:
            if ticket.item.stop.is_set():
                ticket.ready.set_result(None)
                continue
            self._holder = ticket
            ticket.ready.set_result(None)

    @asynccontextmanager
    async def decision(
        self, item: WorkItem, *, stop: StopSignal | None = None
    ) -> AsyncIterator[bool]:
        """Remove cancelled waiters, including a cancellation racing with grant."""
        signal = combine_stops(stop, item.stop)
        if signal.is_set():
            yield False
            return
        item.phase = Phase.READY
        ticket = _Ticket(item, asyncio.get_running_loop().create_future())
        if item.proactive:
            queue = self._proactive
        elif item.decisions:
            queue = self._resumes
        else:
            queue = self._fresh.setdefault(item.owner, deque())
        queue.append(ticket)
        submitted = perf_counter()
        stopped = None
        try:
            self._dispatch()
            if not ticket.ready.done():
                stopped = asyncio.create_task(signal.wait())
                await asyncio.wait(
                    (ticket.ready, stopped), return_when=asyncio.FIRST_COMPLETED
                )
            if signal.is_set():
                yield False
                return
            assert self._holder is ticket
            item.decisions += 1
            item.phase = Phase.DECIDING
            wait_ms = (perf_counter() - submitted) * 1000
            observe(
                "slice_first_ms" if item.decisions == 1 else "slice_resume_ms", wait_ms
            )
            logger.debug(
                "session_slice.granted",
                work_id=item.key,
                decision=item.decisions,
                wait_ms=round(wait_ms),
                queued=self.queued,
            )
            yield True
        finally:
            if self._holder is ticket:
                self._holder = None
            elif ticket in queue:
                queue.remove(ticket)
                if not queue and self._fresh.get(item.owner) is queue:
                    del self._fresh[item.owner]
            self._dispatch()
            if stopped is not None:
                stopped.cancel()
                await asyncio.gather(stopped, return_exceptions=True)
