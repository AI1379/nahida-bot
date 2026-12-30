"""Bind the loop's trusted batch to the optional native invocation ledger."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import defaultdict, deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from nahida_bot.core.context import current_agent_run, current_session
from nahida_bot.core.task_runtime.effects import Effect, digest
from nahida_bot.core.tool_scope import current_tool_scope

if TYPE_CHECKING:
    from nahida_bot.agent.providers import ToolCall
    from nahida_bot.core.task_runtime.stop import StopSignal
    from nahida_bot.core.task_runtime.slices import WorkItem
    from nahida_bot.plugins.registry import ToolEntry, ToolRegistry
    from nahida_bot.identity.authorization import AuthorizationGate


type Policy = tuple[list[str] | None, list[str]]
type Facts = tuple[str | None, bool, str, bytes, bytes, int, str, int]


class PermitPool(Protocol):
    def issue(self, facts: Facts, parent: Policy) -> object: ...
    def revoke(self, permit: object) -> None: ...
    def consume(self, permit: object, facts: Facts, current: Policy) -> None: ...
    def release(self, permit: object) -> None: ...


_children: ContextVar[set[asyncio.Task[Any]] | None] = ContextVar(
    "permit_callbacks", default=None
)


def hold_callback(task: asyncio.Task[Any]) -> None:
    """A detached M5 callback may outlive the cancelled Python observer."""
    active = _children.get()
    if active is not None:
        active.add(task)
        task.add_done_callback(active.discard)


@contextmanager
def _hold_permit(pool: PermitPool, permit: object) -> Iterator[None]:
    children: set[asyncio.Task[Any]] = set()
    token = _children.set(children)
    try:
        yield
    finally:
        _children.reset(token)
        pending = {task for task in children if not task.done()}
        if not pending:
            pool.release(permit)
        else:
            # Keep the lease until every callback actually unwinds. Late
            # completion cannot release another generation's handle.
            def finished(task: asyncio.Task[Any]) -> None:
                pending.discard(task)
                if not pending:
                    pool.release(permit)

            for task in tuple(pending):
                task.add_done_callback(finished)


@dataclass(frozen=True, slots=True)
class Boundary:
    """A trusted non-tool entrypoint after its own ACL check, not model input."""

    action: str
    actor: str
    target: str
    arguments: str
    source: str
    generation: int
    requires_identity: bool = False

    def facts(self) -> Facts:
        return (
            self.actor or None,
            self.requires_identity,
            self.action,
            _digest(self.target),
            _digest(self.arguments),
            0,
            self.source,
            self.generation,
        )

    @contextmanager
    def consume(self, pool: PermitPool, live: Boundary) -> Iterator[None]:
        # Each adapter may authorize only its own operation. The Python gate
        # still owns policy; Rust rejects a changed target, arguments or epoch.
        allowed = ([self.action], [])
        expected, current = self.facts(), live.facts()
        handle = pool.issue(expected, allowed)
        try:
            pool.consume(handle, current, allowed)
        except (TypeError, ValueError, OverflowError):
            pool.revoke(handle)
            raise
        with _hold_permit(pool, handle):
            yield


def policy_watch(
    read: Callable[[], AuthorizationGate | None], actor: str, chat: str
) -> Callable[[], bool]:
    """Observe the exact trusted inputs, without repeating a model review."""
    from nahida_bot.identity.authorization import AuthorizationGate

    gate = read()
    if not isinstance(gate, AuthorizationGate):
        return lambda: read() is gate

    def facts() -> tuple[object, ...]:
        return (
            gate.enabled,
            gate.mode_for(actor, chat),
            gate.is_admin(actor),
            gate.allowed_chats_for(chat),
            gate.reviewer,
        )

    approved = facts()
    return lambda: read() is gate and facts() == approved


@dataclass(frozen=True, slots=True)
class _Dispatch:
    work: WorkItem | None
    revision: int
    actor: str
    chat: str
    stop: StopSignal | None
    gated: bool
    gate: Callable[[], AuthorizationGate | None] | None

    def check(self) -> None:
        work = self.work
        if (self.stop and self.stop.is_set()) or (
            work
            and (
                work.invalidated or work.stop.is_set() or work.revision != self.revision
            )
        ):
            raise PermissionError("Work revision no longer active")


_dispatch: ContextVar[tuple[_Dispatch, Sequence[ToolCall]] | None] = ContextVar(
    "tool_dispatch", default=None
)
_slot: ContextVar[tuple[int, int] | None] = ContextVar("decision_slot", default=None)
current_tool_revision: ContextVar[int] = ContextVar("tool_revision", default=0)
_tool_check: ContextVar[Callable[[], None] | None] = ContextVar(
    "live_tool_check", default=None
)


def check_tool_authority() -> None:
    check = _tool_check.get()
    if check is not None:
        check()


@contextmanager
def independent_tool_call() -> Iterator[None]:
    """A child Agent receives its own task authority, retaining delegation limits."""
    check = _tool_check.set(None)
    revision = current_tool_revision.set(0)
    children = _children.set(None)
    try:
        yield
    finally:
        _children.reset(children)
        current_tool_revision.reset(revision)
        _tool_check.reset(check)


@contextmanager
def tool_slot(step: int, index: int) -> Iterator[None]:
    """The trusted step and batch position, never a model-provided call ID."""
    token = _slot.set((step, index))
    try:
        yield
    finally:
        _slot.reset(token)


@contextmanager
def dispatch_context(
    work: WorkItem | None,
    revision: int,
    actor: str,
    chat: str,
    stop: StopSignal | None,
    calls: Sequence[ToolCall],
    gated: bool = False,
    gate: Callable[[], AuthorizationGate | None] | None = None,
) -> Iterator[None]:
    """Expose trusted loop inputs, never infer identity from a session string."""
    ctx = _Dispatch(work, revision, actor, chat, stop, gated, gate)
    token = _dispatch.set((ctx, calls))
    # Plugin generation checks are also available with the Python session
    # scheduler. They must see a real work revision even without a permit pool.
    live = _tool_check.set(ctx.check)
    version = current_tool_revision.set(revision)
    try:
        yield
    finally:
        current_tool_revision.reset(version)
        _tool_check.reset(live)
        _dispatch.reset(token)


def _policy() -> Policy:
    scope = current_tool_scope.get()
    allow = None if scope.allowlist is None else list(scope.allowlist)
    return allow, list(scope.denylist)


def _digest(value: object) -> bytes:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("ascii")).digest()


def _target(dispatch: _Dispatch | None) -> bytes:
    session = current_session.get()
    run = current_agent_run.get()
    return _digest(
        (
            dispatch.work.key if dispatch and dispatch.work else None,
            dispatch.chat if dispatch else None,
            run.run_id if run else None,
            None
            if session is None
            else (
                session.platform,
                session.chat_id,
                session.chat_address.chat_key if session.chat_address else None,
                session.session_id,
                session.workspace_id,
                session.conversation_id,
                session.reply_route,
                session.transport_address,
                session.credential_id,
                session.origin,
            ),
        )
    )


def _arguments(call: ToolCall, entry: ToolEntry, gated: bool) -> bytes:
    # The loop strips the model's allowed_chats and attaches its own value
    # *after* authorization. Only exclude it from the pre-review comparison.
    args = call.arguments
    if gated and entry.scope == "chat_domain":
        args = {k: v for k, v in args.items() if k != "allowed_chats"}
    return _digest((call.call_id, args))


class PermitBatch:
    """Freeze facts before async policy review; grant only at actual dispatch."""

    @classmethod
    def capture(
        cls,
        registry: ToolRegistry,
        entries: dict[str, ToolEntry],
        pool: PermitPool | None,
    ) -> PermitBatch | None:
        # The loop hands the batch off once. Don't propagate sibling arguments
        # or a reusable authorization context into tasks created by handlers.
        pending = _dispatch.get()
        if pending is not None:
            _dispatch.set(None)
        if pool is None:
            return None
        return (
            cls(registry, entries, *pending)
            if pending is not None
            else cls(registry, entries)
        )

    def __init__(
        self,
        registry: ToolRegistry,
        entries: dict[str, ToolEntry],
        ctx: _Dispatch | None = None,
        calls: Sequence[ToolCall] = (),
    ) -> None:
        self.closed = False
        self.generations = {name: registry.generation(name) for name in entries}
        self.dispatch = ctx
        self._invoking = ContextVar("tool_invoking", default=False)
        self.parent = _policy()
        self.authorized = (
            policy_watch(ctx.gate, ctx.actor, ctx.chat) if ctx and ctx.gate else None
        )
        self.target = _target(ctx)
        session = current_session.get()
        self.actor = session.actor_account_key if session else ""
        self.chat = (
            session.chat_address.chat_key if session and session.chat_address else ""
        )
        # Duplicate provider IDs are serialized, not considered the same call.
        self.pending: dict[tuple[str, str], deque[bytes | None]] = defaultdict(deque)
        if ctx:
            for call in calls:
                if entry := entries.get(call.name):
                    try:
                        digest = _arguments(call, entry, ctx.gated)
                    except (TypeError, ValueError, RecursionError):
                        digest = None
                    self.pending[call.call_id, call.name].append(digest)

    def effect(self, call: ToolCall, entry: ToolEntry) -> Effect:
        run = current_agent_run.get()
        slot = _slot.get()
        if (
            not run
            or not run.task_id
            or not self.dispatch
            or slot is None
            or self.closed
            or self._invoking.get()
        ):
            raise PermissionError("Missing live operation context")
        # The attempt lives in SQLite, not in the logical key. Re-executing
        # this same call position cannot earn another send by changing arguments.
        return Effect(
            "tool:" + digest(run.session_id),
            digest(run.task_id, slot),
            digest(
                self.actor,
                self.target.hex(),
                self.dispatch.revision,
                entry.plugin_id,
                entry.name,
                call.arguments,
            ),
        )

    def _reviewed_arguments(self, call: ToolCall, entry: ToolEntry) -> bytes:
        ctx = self.dispatch
        if ctx is None:
            return _arguments(call, entry, False)
        if ctx.actor != self.actor or ctx.chat != self.chat:
            raise PermissionError
        queue = self.pending.get((call.call_id, call.name))
        digest = _arguments(call, entry, ctx.gated)
        if not queue or queue.popleft() != digest:
            raise PermissionError
        if ctx.gated and entry.scope == "chat_domain":
            return _arguments(call, entry, False)
        return digest

    def acquire(
        self, pool: PermitPool, registry: ToolRegistry, entry: ToolEntry, call: ToolCall
    ) -> object:
        # Avoid importing the identity/plugin graph during AgentLoop startup.
        from nahida_bot.identity.authorization import ADMIN_ONLY_TOOLS, PRIVILEGED_TOOLS

        ctx = self.dispatch
        privileged = (
            entry.requires_admin
            or entry.name in PRIVILEGED_TOOLS
            or entry.name in ADMIN_ONLY_TOOLS
        )
        if self.closed or self._invoking.get():
            raise PermissionError
        if (privileged or entry.scope) and not (ctx and ctx.gated):
            raise PermissionError
        revision = ctx.revision if ctx else 0
        # Unregistering and re-registering the very same immutable Python
        # object must still invalidate every in-flight approval for the old one.
        expected: Facts = (
            self.actor or None,
            privileged,
            entry.name,
            self.target,
            self._reviewed_arguments(call, entry),
            revision,
            entry.plugin_id,
            self.generations[entry.name],
        )
        permit = pool.issue(expected, self.parent)
        try:
            live = registry.get(call.name)
            work = ctx.work if ctx else None
            if (
                live is None
                or live is not entry
                or registry.generation(entry.name) != self.generations[entry.name]
                or (ctx and ctx.stop and ctx.stop.is_set())
                or (self.authorized and not self.authorized())
            ):
                raise PermissionError
            if work and (work.stop.is_set() or work.invalidated):
                raise PermissionError
            session = current_session.get()
            actor = session.actor_account_key if session else ""
            current: Facts = (
                actor or None,
                privileged,
                live.name,
                _target(ctx),
                _arguments(call, live, False),
                work.revision if work else revision,
                live.plugin_id,
                registry.generation(live.name),
            )
            policy = _policy()
        except BaseException:
            pool.revoke(permit)
            raise
        try:
            pool.consume(permit, current, policy)
        except (TypeError, ValueError, OverflowError):
            # Conversion failed before Rust could consume the grant. A native
            # policy refusal (PermissionError), by contrast, already burned it.
            pool.revoke(permit)
            raise
        return permit

    def _check_live(self) -> None:
        """A grant to enter a handler must not outlive a superseding request."""
        if self.dispatch:
            self.dispatch.check()
        if self.closed or (self.authorized and not self.authorized()):
            raise PermissionError("Tool authority expired")

    @contextmanager
    def invoking(self, pool: PermitPool, permit: object) -> Iterator[None]:
        # Concurrent siblings have separate contexts. A child Agent gets a new
        # batch, but a direct re-entry cannot borrow a sibling's approval.
        token = self._invoking.set(True)
        live = _tool_check.set(self._check_live)
        revision = current_tool_revision.set(
            self.dispatch.revision if self.dispatch else 0
        )
        try:
            with _hold_permit(pool, permit):
                yield
        finally:
            current_tool_revision.reset(revision)
            _tool_check.reset(live)
            self._invoking.reset(token)
