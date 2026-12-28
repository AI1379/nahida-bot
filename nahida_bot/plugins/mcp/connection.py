"""One owner task per MCP connection, including both AnyIO context exits."""

from __future__ import annotations

import asyncio
import contextvars
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

import structlog

from nahida_bot.plugins.mcp.config import MCPServerConfig

if TYPE_CHECKING:
    from mcp import ClientSession

logger = structlog.get_logger(__name__)

# The plugin host gives a retiring handler a bounded drain window. Never
# silently replace a process or consumer that did not acknowledge closure.
_DRAIN_SECONDS = 4.0


class MCPServerConnection:
    """Manage one stdio/SSE/HTTP session. A retired object cannot reconnect."""

    def __init__(self, server_key: str, config: MCPServerConfig) -> None:
        self._server_key = server_key
        self._config = config
        self._session: ClientSession | None = None
        self._owner: asyncio.Task[None] | None = None
        self._ready: asyncio.Future[None] | None = None
        self._stop = asyncio.Event()
        self._retired = asyncio.Event()
        self._retry_lock = asyncio.Lock()
        self._cleanup_failed = False

    @property
    def server_key(self) -> str:
        return self._server_key

    @property
    def is_connected(self) -> bool:
        return (
            self._session is not None
            and not self._stop.is_set()
            and not self._retired.is_set()
        )

    async def connect(self) -> None:
        """Share an in-progress startup and wait for readiness or failure."""
        if self._retired.is_set() or self._cleanup_failed:
            raise RuntimeError("MCP connection retired")
        owner, ready = self._owner, self._ready
        fresh = owner is None or owner.done()
        if fresh:
            ready = self._ready = asyncio.get_running_loop().create_future()
            self._stop = asyncio.Event()
            owner = self._owner = asyncio.create_task(
                self._serve(ready, self._stop),
                name=f"mcp:{self._server_key}",
                context=contextvars.Context(),
            )
            owner.add_done_callback(self._observe, context=contextvars.Context())
        assert owner is not None and ready is not None
        try:
            await asyncio.wait((ready, owner), return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            if fresh and self._owner is owner:
                await self._stop_owner()
            raise
        if owner.done() and not owner.cancelled():
            owner.result()
        if owner is not self._owner or not self.is_connected:
            raise RuntimeError("MCP connection stopped before startup completed")

    @staticmethod
    def _observe(task: asyncio.Task[None]) -> None:
        # The owner may fail long after connect returned. Consume its result
        # even when the plugin is already retiring.
        if not task.cancelled() and task.exception() is not None:
            logger.warning(
                "mcp.owner_failed", error_type=type(task.exception()).__name__
            )

    async def _serve(self, ready: asyncio.Future[None], stop: asyncio.Event) -> None:
        """AnyIO task groups need their opening task to do the closing."""
        from mcp import ClientSession

        stack = AsyncExitStack()
        try:
            read, write = await self._open_transport(stack)
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            if stop.is_set() or self._retired.is_set():
                return
            self._session = session
            ready.set_result(None)
            logger.info(
                "mcp.server_connected",
                server=self._server_key,
                transport=self._config.transport,
            )
            await stop.wait()
        finally:
            stop.set()
            self._session = None
            try:
                await stack.aclose()
            except BaseException as exc:
                self._cleanup_failed = True
                raise RuntimeError("MCP session cleanup unconfirmed") from exc

    def retire(self) -> None:
        """Forbid an old handler from reconnecting before cleanup is scheduled."""
        self._retired.set()

    async def disconnect(self) -> None:
        """Permanently fence this connection before yielding to cleanup."""
        self.retire()
        await self._stop_owner()
        logger.info("mcp.server_disconnected", server=self._server_key)

    async def _stop_owner(self) -> None:
        owner = self._owner
        if owner is not None:
            if not self._stop.is_set():
                self._stop.set()
                if self._ready is not None and not self._ready.done():
                    owner.cancel()
            _, pending = await asyncio.wait({owner}, timeout=_DRAIN_SECONDS)
            if pending:
                self._cleanup_failed = True
            elif owner is self._owner:
                self._owner = None
                self._ready = None
        if self._cleanup_failed:
            raise RuntimeError("MCP session cleanup unconfirmed")

    async def list_tools(self) -> list[Any]:
        """List tools across pages of the same active session."""
        session = self._session
        if session is None or not self.is_connected:
            raise RuntimeError(f"MCP server {self._server_key} is not connected")
        all_tools: list[Any] = []
        cursor: str | None = None
        while True:
            result = await session.list_tools(cursor=cursor)
            if session is not self._session or not self.is_connected:
                raise RuntimeError("MCP session changed during tool discovery")
            all_tools.extend(result.tools)
            cursor = getattr(result, "nextCursor", None)
            if not cursor:
                return all_tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        session = self._session
        if session is None or not self.is_connected:
            raise RuntimeError(f"MCP server {self._server_key} is not connected")
        return await session.call_tool(name, arguments=arguments)

    async def reconnect(self) -> bool:
        """Coalesce retries and wake backoff immediately on explicit removal."""
        previous = self._owner
        async with self._retry_lock:
            if self._retired.is_set() or self._cleanup_failed:
                return False
            if previous is not self._owner and self.is_connected:
                return True
            await self._stop_owner()
            for attempt in range(self._config.reconnect_attempts):
                if self._retired.is_set() or self._cleanup_failed:
                    return False
                try:
                    await self.connect()
                    return not self._retired.is_set()
                except Exception:
                    logger.warning(
                        "mcp.reconnect_attempt_failed",
                        server=self._server_key,
                        attempt=attempt + 1,
                    )
                if (
                    attempt + 1 < self._config.reconnect_attempts
                    and not self._cleanup_failed
                ):
                    delay = self._config.reconnect_delay_seconds * (attempt + 1)
                    try:
                        await asyncio.wait_for(self._retired.wait(), timeout=delay)
                        return False
                    except TimeoutError:
                        pass
            logger.error("mcp.reconnect_exhausted", server=self._server_key)
            return False

    async def _open_transport(self, stack: AsyncExitStack) -> tuple[Any, Any]:
        """Have the lifetime task enter and unwind the entire transport stack."""
        transport = self._config.transport
        if transport == "stdio":
            from mcp import StdioServerParameters
            from mcp.client.stdio import stdio_client

            cm = stdio_client(
                StdioServerParameters(
                    command=self._config.command,
                    args=self._config.args,
                    env=self._config.env or None,
                )
            )
        elif transport == "sse":
            from mcp.client.sse import sse_client

            cm = sse_client(url=self._config.url, headers=self._config.headers or None)
        elif transport == "streamable-http":
            from mcp.client.streamable_http import streamable_http_client

            cm = streamable_http_client(url=self._config.url)
        else:
            raise ValueError(f"Unknown MCP transport: {transport!r}")
        # streamable_http additionally yields a get_session_id callable.
        streams = await stack.enter_async_context(cm)
        return streams[0], streams[1]
