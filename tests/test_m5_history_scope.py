"""M5 history reads must be constrained before querying the shared turn store."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from nahida_bot.agent.context import ContextBuilder
from nahida_bot.agent.loop import AgentLoop
from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
from nahida_bot.agent.providers import ProviderResponse, ToolCall
from nahida_bot.core.context import SessionContext
from nahida_bot.identity.authorization import AuthorizationGate, ChatDomainIndex
from nahida_bot.plugins.catalog import require_plugin_native
from nahida_bot.plugins.tool_executor import RegistryToolExecutor
from tests import test_m5_ports
from tests.test_m5_edges import ALICE, CHAT, acting, identity, load

host = test_m5_ports.host
ACTIVE = f"{CHAT}:abc12345"
SIBLING = "test:group:sibling"
PRIVATE = "test:private:bob"
ADMIN = "test:user:admin"


@pytest.fixture
async def reader(host, tmp_path):
    memory = SQLiteMemoryStore(host.db)
    for session, marker in (
        (ACTIVE, "own"),
        (SIBLING, "sibling"),
        (PRIVATE, "private"),
    ):
        await memory.ensure_session(session)
        await memory._repo.append_turn(
            session,
            role="user",
            content=f"synthetic-{marker}",
            metadata={"message_id": marker},
        )
    host.manager.set_runtime_services(memory_store=memory)
    host.app._authorization_gate = AuthorizationGate(
        frozenset({ADMIN}), domains=ChatDomainIndex({"group": [CHAT, SIBLING]})
    )
    await load(
        host.manager,
        tmp_path,
        """
        class Example(Plugin):
            async def on_load(self):
                schema = {"type":"object", "properties":{
                    key: {"type":"string"}
                    for key in ("mode","chat_address","session_id","message_id","query")
                }}
                self.api.register_tool("history_probe", "test", schema, self.read)
            async def read(self, **selection):
                rows = await self.api.read_chat_history(**selection)
                return ",".join(row["content"] for row in rows)
        """,
        permissions={"memory": {"read": True}},
    )
    return host.manager.tool_registry.get("history_probe").handler


async def test_bound_history_defaults_and_anchors_stay_in_the_current_chat(reader):
    with acting(replace(identity(ALICE), session_id=ACTIVE)):
        for params in ({}, {"session_id": ACTIVE}, {"chat_address": CHAT}):
            assert await reader(**params) == "synthetic-own"
        assert await reader(mode="around_message", message_id="own") == "synthetic-own"
        assert await reader(mode="around_message", message_id="private") == ""
        assert await reader(mode="search", query="synthetic") == "synthetic-own"


@pytest.mark.parametrize(
    "selection",
    [
        {"chat_address": PRIVATE},
        {"session_id": PRIVATE},
        # SQLite uses session_id in preference to chat_address.
        {"chat_address": CHAT, "session_id": PRIVATE},
        {"chat_address": PRIVATE, "session_id": ACTIVE},
        {"mode": "around_message", "message_id": "private", "session_id": PRIVATE},
    ],
)
async def test_memory_read_grant_does_not_authorize_foreign_history(reader, selection):
    with (
        acting(replace(identity(ALICE), session_id=ACTIVE)),
        pytest.raises(PermissionError),
    ):
        await reader(**selection)


@pytest.mark.parametrize(
    "context",
    [None, SessionContext("", "", "", authenticated_account_key=ALICE)],
    ids=["detached", "no-route"],
)
async def test_empty_history_scope_never_scans_all_sessions(reader, context):
    with acting(context):
        for params in (
            {},
            {"chat_address": "", "session_id": ""},
            {"session_id": PRIVATE},
        ):
            with pytest.raises(PermissionError):
                await reader(**params)


async def test_builtin_history_keeps_authorized_domain_and_admin_reads(host, reader):
    await test_m5_ports.enable(host, test_m5_ports.BUILTIN)
    history = host.manager.tool_registry.get("read_chat_history").handler
    with acting(replace(identity(ALICE), session_id=ACTIVE)):
        assert "synthetic-sibling" in await history(mode="recent", chat_address=SIBLING)
        with pytest.raises(PermissionError):
            await history(mode="recent", chat_address=CHAT, session_id=PRIVATE)
    with acting(replace(identity(ADMIN), session_id=ACTIVE)):
        assert "synthetic-private" in await history(mode="recent", session_id=PRIVATE)


@pytest.mark.parametrize("name", ["history_probe", "read_chat_history"])
async def test_agent_cannot_route_private_history_through_an_allowed_chat(
    host, reader, name
):
    await test_m5_ports.enable(host, test_m5_ports.BUILTIN)
    pool = require_plugin_native().PermitPool(1)
    executor = RegistryToolExecutor(host.manager.tool_registry, permit_pool=pool)
    loop = AgentLoop(
        provider=Mock(),
        context_builder=ContextBuilder(),
        tool_executor=executor,
        authorization=host.app._authorization_gate,
    )

    async def read(target):
        call = ToolCall(
            "id", name, {"mode": "recent", "chat_address": CHAT, "session_id": target}
        )
        (response,) = await loop._execute_tools(
            response=ProviderResponse(content=None, tool_calls=[call]),
            tools=executor.definitions(),
            sender_account_key=ALICE,
            chat_address=CHAT,
        )
        return json.loads(response.content)

    with acting(replace(identity(ALICE), session_id=ACTIVE)):
        assert "synthetic-own" in (await read(ACTIVE))["output"]
        denied = await read(PRIVATE)
        assert denied["status"] == "error" and not denied["output"]
        assert "synthetic-private" not in str(denied)
    assert pool.snapshot == (1, 0, 0)
