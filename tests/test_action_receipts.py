"""Compare what the model and ledger see with actual plugin outcomes."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nahida_bot.agent.context import ContextBuilder
from nahida_bot.agent.loop import AgentLoop
from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
from nahida_bot.agent.metrics import MetricsCollector
from nahida_bot.agent.providers import ProviderResponse, ToolCall
from nahida_bot.core.context import current_session
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.sqlite_agent_run_repo import SQLiteAgentRunStore
from nahida_bot.plugins.builtin.tools.memory import MemoryTools
from nahida_bot.plugins.mcp.plugin import MCPPlugin
from nahida_bot.plugins.registry import ToolEntry, ToolRegistry
from nahida_bot.plugins.tool_executor import RegistryToolExecutor
from tests.helpers import RecordingMockBotAPI
from tests.test_agent_loop import _QueuedProvider
from tests.test_api_bridge import _api
from tests.test_persistent_tool_memory import context


@pytest.fixture
async def db():
    engine = DatabaseEngine(":memory:")
    await engine.initialize()
    try:
        yield engine
    finally:
        await engine.close()


async def _roundtrip(db, registry, name, **arguments):
    call = ToolCall(call_id="test", name=name, arguments=arguments)
    provider = _QueuedProvider(
        responses=[
            ProviderResponse(content="", tool_calls=[call]),
            ProviderResponse(content="done"),
        ]
    )
    executor = RegistryToolExecutor(registry)
    store = SQLiteAgentRunStore(db)
    loop = AgentLoop(
        provider=provider,
        context_builder=ContextBuilder(),
        metrics=MetricsCollector(),
        run_store=store,
        tool_executor=executor,
    )
    result = await loop.run(
        user_message="test", system_prompt="test", tools=executor.definitions()
    )
    feedback = json.loads(provider.observed_messages[-1][-1].content)
    (receipt,) = await store.list_receipts(result.trace_id)
    assert feedback["status"] == receipt["status"]
    evidence = json.loads(receipt["evidence_json"])
    if feedback["status"] == "error":
        assert feedback["error"]["code"] == evidence["error_code"]
        assert not feedback["error"]["retryable"]
        assert feedback["output"] is None
    return feedback


@pytest.fixture
def memory_tools(tmp_path, db):
    api, _, registry, _ = _api(tmp_path, memory_store=SQLiteMemoryStore(db))
    for definition in MemoryTools(api).definitions():
        definition.register(api)
    api.activate_registrations()
    token = current_session.set(context())
    try:
        yield registry
    finally:
        current_session.reset(token)
        api.deactivate_registrations()


@pytest.mark.parametrize("case", ["valid", "bad_evidence", "secret"])
async def test_memory_write_result_matches_storage(db, memory_tools, case):
    result = await _roundtrip(
        db,
        memory_tools,
        "memory_write",
        content="api_key=secret-value" if case == "secret" else "Alice prefers tea.",
        subject="current_sender",
        evidence_turn_ids=[999999] if case == "bad_evidence" else [],
    )
    count = (await db.fetch_one("SELECT count(*) AS n FROM memory_items"))["n"]
    if case == "valid":
        assert count == 1
        assert result["status"] == "ok"
        assert result["output"].startswith("Memory stored:")
    else:
        assert count == 0
        assert result["status"] == "error"
        assert result["error"]["code"] == "memory_write_rejected"
        assert "secret-value" not in str(result)
        if case == "bad_evidence":
            assert "evidence_turn_ids" in result["error"]["message"]


@pytest.mark.parametrize(
    "failure,code",
    [
        (None, "memory_write_unconfirmed"),
        (RuntimeError("sensitive value"), "memory_write_failed"),
    ],
)
async def test_no_memory_confirmation_or_internal_error(
    db, memory_tools, failure, code, monkeypatch
):
    from nahida_bot.plugins.api_bridge import RealBotAPI

    monkeypatch.setattr(
        RealBotAPI, "memory_store", AsyncMock(return_value=None, side_effect=failure)
    )
    result = await _roundtrip(
        db, memory_tools, "memory_write", content="Alice prefers tea."
    )
    assert result["status"] == "error"
    assert result["error"]["code"] == code
    assert "sensitive value" not in str(result)


async def test_memory_update_without_replacement_is_not_confirmed(db, memory_tools):
    result = await _roundtrip(
        db,
        memory_tools,
        "memory_update",
        item_id="absent",
        content="Alice prefers tea.",
    )
    assert result["error"]["code"] == "memory_update_unconfirmed"


@pytest.fixture
async def mcp_tools():
    api = RecordingMockBotAPI()
    plugin = MCPPlugin(api, SimpleNamespace(config={"servers": {}}))
    await plugin.on_load()
    registry = ToolRegistry()
    for name, tool in api.registered_tools.items():
        registry.register(ToolEntry(name=name, plugin_id="mcp", **tool))
    return plugin, api, registry


async def test_mcp_policy_denial_reaches_receipt_and_model(db, mcp_tools):
    _, api, registry = mcp_tools
    result = await _roundtrip(
        db,
        registry,
        "mcp_add_server",
        server_key="example",
        transport="sse",
        url="https://example.invalid/sse?token=private",
    )
    assert await api.plugin_data_get("server:example") is None
    assert result["status"] == "error"
    assert result["error"]["code"] == "mcp_policy_denied"
    assert "token=private" not in str(result)


@pytest.mark.parametrize(
    "status,code",
    [
        ("connected", None),
        ("disabled", None),
        ("connect_failed", "mcp_connect_failed"),
    ],
)
async def test_mcp_connection_outcome(db, mcp_tools, status, code):
    plugin, _, registry = mcp_tools
    plugin.add_server = AsyncMock(return_value={"status": status})
    result = await _roundtrip(
        db,
        registry,
        "mcp_add_server",
        server_key="fixture",
        transport="sse",
        enabled=status != "disabled",
    )
    if code:
        assert result["error"]["code"] == code
        assert "saved" in result["error"]["message"]
    else:
        assert result["status"] == "ok"
        assert json.loads(result["output"])["status"] == status


@pytest.mark.parametrize("name", ["mcp_reload_server", "mcp_remove_server"])
async def test_missing_server_cannot_be_reported_as_changed(db, mcp_tools, name):
    _, _, registry = mcp_tools
    result = await _roundtrip(db, registry, name, server_key="unknown")
    assert result["error"]["code"] == "mcp_not_found"


async def test_plain_plugin_output_is_not_parsed_for_errors(db):
    registry = ToolRegistry()
    registry.register(
        ToolEntry(
            "quote",
            "quoted text",
            {"type": "object"},
            AsyncMock(return_value="Error: quoted text"),
            "fixture",
        )
    )
    result = await _roundtrip(db, registry, "quote")
    assert result["status"] == "ok"
    assert result["output"] == "Error: quoted text"
