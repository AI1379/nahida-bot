"""Transient, session-local evidence for corrections during group work."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING

from nahida_bot.core.context import SessionContext
from nahida_bot_sdk.messaging import InboundMessage

if TYPE_CHECKING:
    from nahida_bot.core.task_runtime.slices import WorkItem


class HandledMessages:
    """Keep only IDs across adjacent runs, including a late Joiner flush."""

    def __init__(self) -> None:
        self._ids: OrderedDict[str, tuple[float, bool]] = OrderedDict()

    def mark(self, message_id: str, *, applied: bool = False) -> None:
        if not message_id:
            return
        timestamp, changed = self._ids.get(message_id, (perf_counter(), False))
        self._ids[message_id] = (timestamp, changed or applied)
        if len(self._ids) > 128:
            self._ids.popitem(last=False)

    def ids(self, *, applied_only: bool = False) -> set[str]:
        cutoff = perf_counter() - 900
        while self._ids and next(iter(self._ids.values()))[0] < cutoff:
            self._ids.popitem(last=False)
        if applied_only:
            return {mid for mid, (_, applied) in self._ids.items() if applied}
        return set(self._ids)


def _scope(ctx: SessionContext) -> tuple[str | None, ...]:
    return (
        ctx.session_id,
        ctx.actor_account_key,
        ctx.workspace_id,
        ctx.transport_address,
        ctx.effective_conversation_id,
        ctx.credential_id,
        ctx.reply_route,
    )


@dataclass(frozen=True, slots=True)
class _Evidence:
    scope: tuple[str | None, ...]
    text: str
    received: float
    direct: bool


@dataclass(frozen=True, slots=True)
class Choice:
    work_id: str
    revision: int
    request_ids: tuple[str, ...]
    source_ids: tuple[str, ...]
    held: bool


class GroupAttention:
    """One bounded evidence window per lane. Never infer a target at ingress."""

    def __init__(self) -> None:
        self.handled = HandledMessages()
        self._active: dict[str, WorkItem] = {}
        self._sources: OrderedDict[str, _Evidence] = OrderedDict()

    def start(self, work: WorkItem, ctx: SessionContext) -> None:
        work.scope = _scope(ctx)
        self._active[work.key] = work

    def finish(self, work: WorkItem) -> None:
        self._active.pop(work.key, None)

    def observe(
        self,
        message: InboundMessage,
        ctx: SessionContext,
        received: float,
        *,
        direct: bool = False,
    ) -> None:
        sender = message.sender_context
        if (
            not message.is_group
            or not message.message_id
            or not ctx.authenticated_account_key
            or not message.text.strip()
            or len(message.text) > 2000
            or message.text.lstrip().startswith(message.command_prefix or "/")
            or (sender and (sender.is_self or sender.is_bot))
            or (
                message.message_context
                and message.message_context.message_id
                and message.message_context.message_id != message.message_id
            )
        ):
            return
        self._sources.setdefault(
            message.message_id, _Evidence(_scope(ctx), message.text, received, direct)
        )
        if len(self._sources) > 128:
            self._sources.popitem(last=False)

    def choices(self, caller: WorkItem) -> tuple[Choice, ...]:
        if self._active.get(caller.key) is not caller or not caller.can_change:
            return ()
        visible = caller.initial_ids | caller.update_ids
        # A spoken acknowledgement alone does not change the original task.
        handled = self.handled.ids(applied_only=True)
        now = perf_counter()
        choices = []
        for target in self._active.values():
            if (
                target.proactive
                or not target.can_change
                or not target.owner
                or target.owner != caller.owner
                or target.scope != caller.scope
                or not any(mid and mid in visible for mid in target.message_ids)
            ):
                continue
            # A direct request can steer another item only with its own inputs.
            # A proactive decision may consider the selected observations only.
            direct = caller is not target and not caller.proactive
            allowed = (
                caller.message_ids
                if direct
                else caller.focus_ids
                if caller.proactive
                else visible
            )
            source_ids = tuple(
                mid
                for mid, source in self._sources.items()
                if mid in visible
                and mid in allowed
                and mid not in handled
                and mid not in target.message_ids
                and source.scope == target.scope
                and source.direct == direct
                and source.received > target.changed_at
                and now - source.received < caller.attention_ttl
            )[-16:]
            if source_ids:
                choices.append(
                    Choice(
                        target.key,
                        target.revision,
                        tuple(mid for mid in target.message_ids if mid in visible),
                        source_ids,
                        target.held,
                    )
                )
        return tuple(choices)

    def apply(
        self, caller: WorkItem, offered: tuple[Choice, ...], args: dict[str, object]
    ) -> bool:
        """Commit without yielding. Never accept a model-authored replacement body."""
        action = args.get("action")
        ids = args.get("source_message_ids")
        choice = next((c for c in offered if c.work_id == args.get("work_id")), None)
        if (
            choice is None
            or action not in ("amend", "hold", "resume", "stop")
            or not isinstance(ids, list)
            or not 1 <= len(ids) <= 8
            or not all(isinstance(mid, str) and mid in choice.source_ids for mid in ids)
            or len(set(ids)) != len(ids)
            or (action == "resume" and not choice.held)
            or (action == "hold" and choice.held)
        ):
            return False
        # Unrelated arrivals must not invalidate the snapshot. Compare only the
        # referenced work revision and the selected evidence at commit time.
        current = next(
            (c for c in self.choices(caller) if c.work_id == choice.work_id), None
        )
        if (
            not current
            or current.revision != choice.revision
            or not set(ids) <= set(current.source_ids)
        ):
            return False
        target = self._active[choice.work_id]
        selected = [self._sources[mid] for mid in choice.source_ids if mid in ids]
        if action == "stop":
            target.silent_stop = True
            target.stop.set()
        else:
            if not target.amend(
                "\n".join(s.text for s in selected),
                received=max(s.received for s in selected),
            ):
                return False
            if action in ("hold", "resume"):
                target.held = action == "hold"
        for mid in ids:
            self.handled.mark(mid, applied=True)
        return True
