"""Bind authenticated HTTP writes and device dispatches to durable evidence."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from starlette.datastructures import UploadFile

from nahida_bot.core.task_runtime.effects import (
    Attempt,
    Effect,
    EffectUnconfirmed,
    digest,
    fresh_operation,
)
from nahida_bot.core.task_runtime.permits import Boundary, PermitPool
from nahida_bot.db.repositories.coordination import (
    CoordinationConflict,
    CoordinationStore,
)
from nahida_bot.gateway.auth import require_token

if TYPE_CHECKING:
    from nahida_bot.core.app import Application


class DispatchRejected(RuntimeError):
    """No call was issued by this request."""

    def __init__(self, message: str, receipt: str | None = None):
        super().__init__(message)
        self.receipt = receipt


@dataclass(frozen=True, slots=True)
class GatewayActions:
    store: CoordinationStore
    pool: PermitPool | None

    @classmethod
    def for_app(cls, app: Application) -> GatewayActions | None:
        store = getattr(app, "coordination_store", None)
        if not isinstance(store, CoordinationStore):
            return None
        native = app._coordinator_native
        pool = (
            native.PermitPool(app.settings.agent_runtime.max_tool_invocations)
            if native
            else None
        )
        return cls(store, pool)

    @asynccontextmanager
    async def dispatch(
        self,
        kind: str,
        binding: Callable[[], Boundary],
        operation: Effect | None = None,
    ) -> AsyncIterator[Attempt]:
        """Freeze the intended action before I/O. Recheck just before entry."""
        approved = binding()
        operation = operation or Effect(
            kind,
            fresh_operation(),
            digest(
                approved.actor,
                approved.action,
                approved.target,
                approved.arguments,
                approved.source,
            ),
        )
        async with operation.issue(self.store, kind) as attempt:
            if attempt.receipt:
                raise DispatchRejected("Operation already issued", attempt.receipt)
            current = binding()
            if approved != current:
                raise DispatchRejected("Target changed before dispatch")
            with approved.consume(self.pool, current) if self.pool else nullcontext():
                attempt.started = True
                yield attempt


async def _body_digest(request: Request) -> str:
    # FastAPI parses multipart before dependencies. Hash the spooled file in
    # chunks and rewind it so the upload endpoint sees the original bytes.
    if request.headers.get("content-type", "").split(";")[0].lower() in (
        "multipart/form-data",
        "application/x-www-form-urlencoded",
    ):
        parts = []
        for name, value in (await request.form()).multi_items():
            if isinstance(value, UploadFile):
                checksum = hashlib.sha256()
                while chunk := await value.read(1024 * 1024):
                    checksum.update(chunk)
                await value.seek(0)
                parts.append(
                    (name, value.filename, value.content_type, checksum.hexdigest())
                )
            else:
                parts.append((name, value))
        return digest(parts)
    return hashlib.sha256(await request.body()).hexdigest()


async def coordinate_write(request: Request) -> AsyncIterator[None]:
    """Protected routes only. /api/send has its own channel receipt semantics."""
    if (
        request.method not in {"PUT", "PATCH", "POST", "DELETE"}
        or request.scope["route"].path == "/api/send"
    ):
        yield
        return
    actions: GatewayActions | None = request.app.state.write_actions
    key = request.headers.get("idempotency-key")
    if key is not None and (
        not key.strip()
        or len(key) > 256
        or len(request.headers.getlist("idempotency-key")) != 1
    ):
        raise HTTPException(422, "Invalid idempotency key")
    if actions is None:
        if key is not None:
            raise HTTPException(503, "Durable operation storage is unavailable")
        yield
        return

    route = request.scope["route"].path
    target = digest(request.method, route, request.path_params)
    query = [(k, v) for k, v in request.query_params.multi_items() if k != "token"]
    arguments = digest(query, await _body_digest(request))
    operation = Effect(
        "admin_write",
        digest(key) if key else fresh_operation(),
        digest(target, arguments),
    )

    def binding() -> Boundary:
        require_token(request)
        return Boundary("admin_write", "webapi", target, arguments, "gateway", 1)

    entered = False
    try:
        async with actions.dispatch("admin_write", binding, operation) as attempt:
            entered = True
            try:
                yield
            except RequestValidationError:
                # Validation occurs before the handler, never an external effect.
                attempt.started = False
                raise
            attempt.receipt = "handler_returned"
    except (CoordinationConflict, EffectUnconfirmed, DispatchRejected) as exc:
        if entered:
            raise
        raise HTTPException(409, "Already issued or awaiting reconciliation") from exc
    except (BlockingIOError, PermissionError) as exc:
        if entered:
            raise
        raise HTTPException(503, "Write admission unavailable") from exc
