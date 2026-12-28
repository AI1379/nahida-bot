"""Tests for MCPServerConnection."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nahida_bot.plugins.mcp.config import MCPServerConfig
from nahida_bot.plugins.mcp.connection import MCPServerConnection


def _stdio_config(**overrides: Any) -> MCPServerConfig:
    return MCPServerConfig(
        transport=overrides.pop("transport", "stdio"),
        command=overrides.pop("command", "echo"),
        args=overrides.pop("args", []),
        **overrides,
    )


def _sse_config(**overrides: Any) -> MCPServerConfig:
    return MCPServerConfig(
        transport=overrides.pop("transport", "sse"),
        url=overrides.pop("url", "http://localhost:3001/sse"),
        **overrides,
    )


def _http_config(**overrides: Any) -> MCPServerConfig:
    return MCPServerConfig(
        transport=overrides.pop("transport", "streamable-http"),
        url=overrides.pop("url", "http://localhost:8080/mcp"),
        **overrides,
    )


class TestMCPServerConnectionInit:
    def test_initial_state(self) -> None:
        conn = MCPServerConnection("test", _stdio_config())
        assert conn.server_key == "test"
        assert not conn.is_connected


def _mock_session_setup() -> tuple[AsyncMock, dict[str, AsyncMock]]:
    """Create mock session and transport context managers."""
    mock_session = AsyncMock()
    mock_session.initialize = AsyncMock()

    mock_session_cm = AsyncMock()
    mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session_cm.__aexit__ = AsyncMock(return_value=None)

    return mock_session, {"ClientSession": MagicMock(return_value=mock_session_cm)}


class TestMCPServerConnectionConnect:
    @pytest.mark.asyncio
    async def test_stdio_connect(self) -> None:
        config = _stdio_config()
        conn = MCPServerConnection("fs", config)

        mock_session, _ = _mock_session_setup()
        mock_transport_cm = AsyncMock()
        mock_transport_cm.__aenter__ = AsyncMock(return_value=("read", "write"))
        mock_transport_cm.__aexit__ = AsyncMock(return_value=None)

        mock_params_cls = MagicMock()

        mock_session_cm = AsyncMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("mcp.ClientSession", return_value=mock_session_cm),
            patch("mcp.StdioServerParameters", mock_params_cls),
            patch("mcp.client.stdio.stdio_client", return_value=mock_transport_cm),
        ):
            await conn.connect()

        assert conn.is_connected
        mock_session.initialize.assert_awaited_once()
        await conn.disconnect()
        mock_session_cm.__aexit__.assert_awaited_once()
        mock_transport_cm.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sse_connect(self) -> None:
        config = _sse_config()
        conn = MCPServerConnection("search", config)

        mock_session = AsyncMock()
        mock_transport_cm = AsyncMock()
        mock_transport_cm.__aenter__ = AsyncMock(return_value=("r", "w"))
        mock_transport_cm.__aexit__ = AsyncMock(return_value=None)

        mock_session_cm = AsyncMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("mcp.ClientSession", return_value=mock_session_cm),
            patch("mcp.client.sse.sse_client", return_value=mock_transport_cm),
        ):
            await conn.connect()

        assert conn.is_connected
        await conn.disconnect()
        mock_session_cm.__aexit__.assert_awaited_once()
        mock_transport_cm.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_streamable_http_connect(self) -> None:
        config = _http_config()
        conn = MCPServerConnection("remote", config)

        mock_session = AsyncMock()
        mock_transport_cm = AsyncMock()
        # streamable_http yields (read, write, get_session_id)
        mock_transport_cm.__aenter__ = AsyncMock(return_value=("r", "w", lambda: None))
        mock_transport_cm.__aexit__ = AsyncMock(return_value=None)

        mock_session_cm = AsyncMock()
        mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cm.__aexit__ = AsyncMock(return_value=None)

        with (
            patch("mcp.ClientSession", return_value=mock_session_cm),
            patch(
                "mcp.client.streamable_http.streamable_http_client",
                return_value=mock_transport_cm,
            ),
        ):
            await conn.connect()

        assert conn.is_connected
        await conn.disconnect()
        mock_session_cm.__aexit__.assert_awaited_once()
        mock_transport_cm.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connect_failure_cleans_up(self) -> None:
        config = _stdio_config()
        conn = MCPServerConnection("bad", config)

        with patch(
            "mcp.client.stdio.stdio_client",
            side_effect=RuntimeError("spawn failed"),
        ):
            with pytest.raises(RuntimeError, match="spawn failed"):
                await conn.connect()

        assert not conn.is_connected


class TestMCPServerConnectionDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_cleans_up(self) -> None:
        config = _stdio_config()
        conn = MCPServerConnection("test", config)
        session, mocks = _mock_session_setup()
        owner = []

        async def enter(*args):
            owner.append(asyncio.current_task())
            return session

        async def exit_cm(*args):
            owner.append(asyncio.current_task())

        session_cm = mocks["ClientSession"].return_value
        session_cm.__aenter__.side_effect = enter
        session_cm.__aexit__.side_effect = exit_cm
        transport = AsyncMock()
        transport.__aenter__.return_value = ("read", "write")
        with (
            patch("mcp.ClientSession", mocks["ClientSession"]),
            patch("mcp.client.stdio.stdio_client", return_value=transport),
        ):
            await conn.connect()
            await conn.disconnect()
            await conn.disconnect()
        assert len(owner) == 2 and owner[0] is owner[1]
        session_cm.__aexit__.assert_awaited_once()
        transport.__aexit__.assert_awaited_once()
        assert not conn.is_connected and conn._owner is None
        assert not await conn.reconnect()

    @pytest.mark.asyncio
    async def test_disconnect_when_not_connected(self) -> None:
        conn = MCPServerConnection("test", _stdio_config())
        await conn.disconnect()  # Should not raise


class TestMCPServerConnectionListTools:
    @pytest.mark.asyncio
    async def test_list_tools_returns_all(self) -> None:
        conn = MCPServerConnection("test", _stdio_config())
        mock_session = AsyncMock()
        mock_session.list_tools.return_value = SimpleNamespace(
            tools=["tool1", "tool2"],
            nextCursor=None,
        )
        conn._session = mock_session

        tools = await conn.list_tools()
        assert tools == ["tool1", "tool2"]

    @pytest.mark.asyncio
    async def test_list_tools_paginated(self) -> None:
        conn = MCPServerConnection("test", _stdio_config())
        mock_session = AsyncMock()
        mock_session.list_tools.side_effect = [
            SimpleNamespace(tools=["tool1"], nextCursor="page2"),
            SimpleNamespace(tools=["tool2", "tool3"], nextCursor=None),
        ]
        conn._session = mock_session

        tools = await conn.list_tools()
        assert tools == ["tool1", "tool2", "tool3"]
        assert mock_session.list_tools.await_count == 2

    @pytest.mark.asyncio
    async def test_list_tools_raises_when_not_connected(self) -> None:
        conn = MCPServerConnection("test", _stdio_config())
        with pytest.raises(RuntimeError, match="not connected"):
            await conn.list_tools()


class TestMCPServerConnectionCallTool:
    @pytest.mark.asyncio
    async def test_call_tool_delegates(self) -> None:
        conn = MCPServerConnection("test", _stdio_config())
        mock_session = AsyncMock()
        expected = SimpleNamespace(content=[], isError=False)
        mock_session.call_tool.return_value = expected
        conn._session = mock_session

        result = await conn.call_tool("my_tool", {"a": 1})
        assert result is expected
        mock_session.call_tool.assert_awaited_once_with("my_tool", arguments={"a": 1})

    @pytest.mark.asyncio
    async def test_call_tool_raises_when_not_connected(self) -> None:
        conn = MCPServerConnection("test", _stdio_config())
        with pytest.raises(RuntimeError, match="not connected"):
            await conn.call_tool("x", {})


class TestMCPServerConnectionReconnect:
    @pytest.mark.asyncio
    async def test_reconnect_success(self) -> None:
        config = _stdio_config(reconnect_attempts=2, reconnect_delay_seconds=0)
        conn = MCPServerConnection("test", config)

        with patch.object(conn, "connect", new_callable=AsyncMock):
            result = await conn.reconnect()

        assert result is True

    @pytest.mark.asyncio
    async def test_reconnect_exhausted(self) -> None:
        config = _stdio_config(reconnect_attempts=2, reconnect_delay_seconds=0)
        conn = MCPServerConnection("test", config)

        with patch.object(
            conn, "connect", new_callable=AsyncMock, side_effect=RuntimeError("fail")
        ):
            result = await conn.reconnect()

        assert result is False


@pytest.mark.parametrize("stop", ["cancel", "disconnect"])
async def test_startup_interruption_unwinds_the_same_session_owner(stop):
    session, mocks = _mock_session_setup()
    session_cm = mocks["ClientSession"].return_value
    transport = AsyncMock()
    transport.__aenter__.return_value = ("read", "write")
    started = asyncio.Event()

    async def initialize():
        started.set()
        await asyncio.Event().wait()

    session.initialize.side_effect = initialize
    connection = MCPServerConnection("offline", _sse_config())
    with (
        patch("mcp.client.sse.sse_client", return_value=transport),
        patch("mcp.ClientSession", mocks["ClientSession"]),
    ):
        task = asyncio.create_task(connection.connect())
        await asyncio.wait_for(started.wait(), 2)
        if stop == "disconnect":
            await connection.disconnect()
            with pytest.raises(RuntimeError, match="stopped"):
                await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await connection.disconnect()
        assert not connection.is_connected and connection._owner is None
        session_cm.__aexit__.assert_awaited_once()
        transport.__aexit__.assert_awaited_once()


async def test_retirement_while_reconnecting_interrupts_backoff_and_fences_late_handlers():
    from nahida_bot.plugins.mcp.tool_adapter import create_tool_handler

    connection = MCPServerConnection(
        "offline", _sse_config(reconnect_attempts=3, reconnect_delay_seconds=180)
    )
    retrying = asyncio.Event()

    async def fail_connect():
        retrying.set()
        raise RuntimeError("no peer")

    handler = create_tool_handler(connection, "offline-tool", timeout=1)
    with patch.object(connection, "connect", side_effect=fail_connect) as connect:
        retry = asyncio.create_task(connection.reconnect())
        await asyncio.wait_for(retrying.wait(), 2)
        await connection.disconnect()
        assert await asyncio.wait_for(retry, 1) is False
        assert "unavailable" in await handler()
        connect.assert_awaited_once()


async def test_close_failure_does_not_authorize_reopening():
    _, mocks = _mock_session_setup()
    session_cm = mocks["ClientSession"].return_value
    session_cm.__aexit__.side_effect = RuntimeError("session did not exit")
    transport = AsyncMock()
    transport.__aenter__.return_value = ("read", "write")
    connection = MCPServerConnection("offline", _sse_config())
    with (
        patch("mcp.client.sse.sse_client", return_value=transport),
        patch("mcp.ClientSession", mocks["ClientSession"]),
    ):
        await connection.connect()
        with pytest.raises(RuntimeError, match="unconfirmed"):
            await connection.disconnect()
        assert not connection.is_connected
        assert not await connection.reconnect()
        with pytest.raises(RuntimeError, match="retired"):
            await connection.connect()
        transport.__aexit__.assert_awaited_once()
        session_cm.__aexit__.assert_awaited_once()


async def test_coalesced_start_then_cancel_one_observer():
    session, mocks = _mock_session_setup()
    started = asyncio.Event()
    allow = asyncio.Event()

    async def initialize():
        started.set()
        await allow.wait()

    session.initialize.side_effect = initialize
    transport = AsyncMock()
    transport.__aenter__.return_value = ("read", "write")
    connection = MCPServerConnection("offline", _sse_config())
    with (
        patch("mcp.client.sse.sse_client", return_value=transport),
        patch("mcp.ClientSession", mocks["ClientSession"]),
    ):
        try:
            primary = asyncio.create_task(connection.connect())
            await asyncio.wait_for(started.wait(), 2)
            observer = asyncio.create_task(connection.connect())
            await asyncio.sleep(0)
            observer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await observer
            allow.set()
            await asyncio.wait_for(primary, 2)
            assert connection.is_connected
            session.initialize.assert_awaited_once()
        finally:
            await connection.disconnect()
        transport.__aexit__.assert_awaited_once()


async def test_uncooperative_cleanup_preserves_the_restart_fence(monkeypatch):
    from nahida_bot.plugins.mcp import connection as module

    monkeypatch.setattr(module, "_DRAIN_SECONDS", 0.02)
    _, mocks = _mock_session_setup()
    release = asyncio.Event()

    async def uncooperative(*args):
        await release.wait()

    transport = AsyncMock()
    transport.__aenter__.return_value = ("read", "write")
    transport.__aexit__.side_effect = uncooperative
    connection = MCPServerConnection("offline", _sse_config())
    with (
        patch("mcp.client.sse.sse_client", return_value=transport),
        patch("mcp.ClientSession", mocks["ClientSession"]),
    ):
        try:
            await connection.connect()
            owner = connection._owner
            with pytest.raises(RuntimeError, match="unconfirmed"):
                await connection.disconnect()
            assert owner and not owner.done()
            assert not await connection.reconnect()
        finally:
            release.set()
            if connection._owner:
                await asyncio.wait_for(connection._owner, 1)
        with pytest.raises(RuntimeError, match="retired"):
            await connection.connect()
        transport.__aexit__.assert_awaited_once()
