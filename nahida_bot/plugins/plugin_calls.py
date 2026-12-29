"""Loop-side callback ownership. Rust grants calls and validates every SDK use."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any, ParamSpec, TypeVar
from uuid import uuid4

import structlog

from nahida_bot.core.context import SessionContext, current_attachments, current_session
from nahida_bot.core.task_runtime.deadlines import remaining_seconds
from nahida_bot.core.task_runtime.dispatch import Admission, ScheduledHandler
from nahida_bot.core.task_runtime.permits import (
    check_tool_authority,
    current_tool_revision,
    hold_callback,
)
from nahida_bot.plugins.catalog import NativeCatalog, Route


class PluginCallbackError(RuntimeError):
    """A handler failure safe to return across the tool boundary."""

    def __init__(self, code: str):
        self.code = code
        self.trace_id = uuid4().hex
        super().__init__(f"{code} ({self.trace_id})")


async def _tool_result(
    handler: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> str:
    from nahida_bot.core.exec_state import ExecCommandError

    try:
        value = await handler(*args, **kwargs)
    except (TimeoutError, ExecCommandError, PermissionError):
        raise
    except Exception as exc:
        error = PluginCallbackError("plugin_handler_failed")
        structlog.get_logger(__name__).warning(
            "plugin.callback_failed",
            trace_id=error.trace_id,
            error_type=type(exc).__name__,
        )
        raise error from None
    if not isinstance(value, str):
        raise PluginCallbackError("plugin_result_invalid")
    if (
        len(value) > 4 * 1024 * 1024
        or len(value.encode("utf-8", errors="replace")) > 4 * 1024 * 1024
    ):
        raise PluginCallbackError("plugin_result_oversized")
    return value


@dataclass(frozen=True, slots=True)
class CallContext:
    owner: PluginCalls
    handle: Any
    actor: str
    revision: int
    attachments: tuple[Any, ...]
    session: SessionContext | None


current_plugin_call: ContextVar[CallContext | None] = ContextVar(
    "plugin_call", default=None
)


# A service gets its own SDK identity. The enclosing handler references must
# nevertheless remain live throughout the call, including waits on storage.
_service_parents: ContextVar[tuple[Callable[[], None], ...]] = ContextVar(
    "plugin_service_parents", default=()
)


def _check_service_parents() -> None:
    parents = _service_parents.get()
    if parents:
        check_tool_authority()
        if remaining_seconds() == 0:
            raise TimeoutError("Plugin service deadline expired")
        for check in parents:
            check()


_P = ParamSpec("_P")
_R = TypeVar("_R")


def bound_operation(fn: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
    """Capture on creation: an async def alone would capture on first await."""

    @wraps(fn)
    def bind(*args: _P.args, **kwargs: _P.kwargs) -> Awaitable[_R]:
        frame = current_plugin_call.get()
        session = current_session.get()
        revision = current_tool_revision.get()

        async def run() -> _R:
            if (
                current_plugin_call.get() is not frame
                or current_session.get() is not session
                or current_tool_revision.get() != revision
            ):
                raise PermissionError("SDK operation belongs to another call")
            if frame is not None:
                frame.owner.catalog.core.check_context(
                    frame.handle, frame.actor, revision
                )
            return await fn(*args, **kwargs)

        return run()

    return inspect.markcoroutinefunction(bind)


class PluginCalls:
    """No callback reference can start work after its route was replaced."""

    def __init__(self, catalog: NativeCatalog, lease: Any) -> None:
        self.catalog = catalog
        self.lease = lease
        self.preparing = True
        self.retired = False
        self._running: set[asyncio.Task[Any]] = set()

    @contextmanager
    def service_scope(self) -> Iterator[None]:
        """Retain this caller even after the child installs its own frame."""
        frame = current_plugin_call.get()
        session = current_session.get()
        revision = current_tool_revision.get()

        def check_parent() -> None:
            if (
                current_session.get() is not session
                or current_tool_revision.get() != revision
            ):
                raise PermissionError("Plugin service caller changed")
            core = self.catalog.core
            if frame is None:
                core.check(self.lease, "call_plugin_service", None)
            else:
                core.check_context(frame.handle, frame.actor, revision)

        token = _service_parents.set((*_service_parents.get(), check_parent))
        try:
            yield
        finally:
            _service_parents.reset(token)

    def check(self, capability: str) -> None:
        _check_service_parents()
        if self.retired:
            raise PermissionError("Plugin generation retired")
        core = self.catalog.core
        if self.preparing:
            core.check_preparing(self.lease, capability)
            return
        frame = current_plugin_call.get()
        if frame is None:
            # A service timer or channel consumer has no caller identity.
            core.check(self.lease, capability, None)
            return
        if current_session.get() is not frame.session:
            raise PermissionError("Plugin callback session changed")
        if frame.owner is not self:
            raise PermissionError("Cannot borrow another plugin's SDK")
        check_tool_authority()
        core.check(self.lease, capability, frame.handle)
        core.check_context(frame.handle, frame.actor, current_tool_revision.get())
        if remaining_seconds() == 0:
            raise TimeoutError("Plugin callback deadline expired")

    @contextmanager
    def _frame(
        self,
        route: Route,
        actor: str,
        *,
        admit: Admission = nullcontext,
        receipt: bool = False,
    ) -> Iterator[None]:
        if self.retired or self.preparing:
            raise PermissionError("Plugin callback inactive")
        _check_service_parents()
        core = self.catalog.core
        revision = current_tool_revision.get()
        call = core.open_call(self.lease, route.ref, actor, revision)
        state = CallContext(
            self,
            call,
            actor,
            revision,
            current_attachments.get(),
            current_session.get(),
        )
        try:
            # Reserve the target before M4 marks the attempt as started. A
            # channel's final send check still needs the *sender's* frame.
            with admit():
                token = current_plugin_call.set(state)
                try:
                    yield
                    # Revocation fences results, except a dispatched send's receipt.
                    if not receipt:
                        core.check_call(call)
                finally:
                    current_plugin_call.reset(token)
        finally:
            core.close_call(call)

    @staticmethod
    def _actor(kind: str, args: tuple[Any, ...]) -> str:
        if kind == "service" and len(args) >= 3:
            return args[2].actor_account_key
        if kind == "surface" and args:
            return getattr(args[0], "actor_account_key", "") or ""
        if kind == "event" and args:
            payload = getattr(args[0], "payload", None)
            actor = getattr(payload, "actor_account_key", "")
            if isinstance(actor, str) and actor:
                return actor
        session = current_session.get()
        return session.actor_account_key if session else ""

    def wrap_sync(
        self, route: Route, handler: Callable[..., Any]
    ) -> Callable[..., Any]:
        def invoke(*args: Any, **kwargs: Any) -> Any:
            with self._frame(route, self._actor(route.kind, args)):
                return handler(*args, **kwargs)

        return invoke

    def wrap(
        self, route: Route, handler: Callable[..., Any], *, receipt: bool = False
    ) -> ScheduledHandler:
        async def invoke(
            admit: Admission, args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> Any:
            handle = None

            async def drive() -> Any:
                nonlocal handle
                with self._frame(
                    route, self._actor(route.kind, args), admit=admit, receipt=receipt
                ):
                    state = current_plugin_call.get()
                    assert state is not None
                    handle = state.handle
                    if route.kind == "tool":
                        return await _tool_result(handler, args, kwargs)
                    result = await handler(*args, **kwargs)
                    if route.kind in ("page", "service") and not isinstance(
                        result, dict
                    ):
                        raise PluginCallbackError("plugin_result_invalid")
                    return result

            if self.retired or self.preparing:
                raise PermissionError("Plugin callback inactive")
            task = asyncio.create_task(
                drive(), name=f"plugin:{self.lease.owner}:{route.kind}:{route.ref}"
            )
            self.track(task)
            hold_callback(task)
            try:
                result = await asyncio.shield(task)
                # The child and observer run on separate loop turns. A route
                # can be withdrawn in between. A channel receipt remains a
                # fact about an already dispatched send and must be settled.
                if not receipt and (
                    not self.catalog.core.active(self.lease)
                    or self.catalog.reference(route.kind, route.name) != route.ref
                ):
                    raise PermissionError("Plugin result retired before delivery")
                return result
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current and current.cancelling():
                    if handle is not None:
                        self.catalog.core.cancel_call(handle)
                    task.cancel()
                    raise
                if self.retired:
                    raise PermissionError("Plugin generation retired") from None
                raise

        return ScheduledHandler(invoke)

    def track(self, task: asyncio.Task[Any]) -> None:
        self._running.add(task)
        task.add_done_callback(self._settled)

    def _settled(self, task: asyncio.Task[Any]) -> None:
        self._running.discard(task)
        if not task.cancelled():
            task.exception()

    def revoke(self) -> None:
        self.retired = True
        self.catalog.core.revoke(self.lease)
        for task in tuple(self._running):
            if task is not asyncio.current_task():
                task.cancel()

    async def drain(self, timeout: float) -> bool:
        pending = {t for t in self._running if not t.done()}
        if not pending:
            return True
        if asyncio.current_task() in pending:
            return False
        _, remaining = await asyncio.wait(pending, timeout=timeout)
        return not remaining
