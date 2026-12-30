"""Isolated tests for retained requests, context budget and background work."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from nahida_bot.agent.context import ContextBudget, ContextBuilder, ContextMessage
from nahida_bot.agent.loop import AgentLoop, ToolExecutionResult
from nahida_bot.agent.memory.models import ConversationTurn
from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
from nahida_bot.agent.providers.base import ModelCapabilities, ToolCall
from nahida_bot.agent.runtime.models import AgentRunContext
from nahida_bot.agent.runtime.transcript import (
    TranscriptProjector,
    transcript_to_payload,
)
from nahida_bot.agent.tokenization import CharacterEstimateTokenizer
from nahida_bot.core.session_runner import SessionRunner
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.sqlite_agent_run_repo import SQLiteAgentRunStore
from nahida_bot.scheduler.models import SchedulerConfig
from nahida_bot.scheduler.service import SchedulerService


@pytest.fixture
async def env():
    db = DatabaseEngine(":memory:")
    await db.initialize()
    try:
        yield db, SQLiteMemoryStore(db)
    finally:
        await db.close()


@pytest.mark.parametrize("later", ["cancel", "cancel the call", "new correction"])
async def test_later_unprojected_turn_survives(env, later):
    db, store = env
    runs = SQLiteAgentRunStore(db)
    session = "milky:private:alice"
    await store.ensure_session(session)
    first = "cancel the call"
    await store.append_turn(
        session,
        ConversationTurn(
            "user", first, metadata={"run_id": "run-old", "message_id": "m-old"}
        ),
    )
    await runs.create_run(
        AgentRunContext(run_id="run-old", session_id=session),
        started_at=(datetime.now(UTC) - timedelta(seconds=5)).isoformat(),
    )
    await runs.save_transcript(
        "run-old",
        transcript_to_payload(
            [
                ContextMessage(
                    role="user",
                    source="user_input",
                    content=first,
                    metadata={"message_id": "m-old"},
                ),
                ContextMessage(role="assistant", source="assistant", content="ack"),
            ]
        ),
    )
    await store.append_turn(
        session,
        ConversationTurn(
            "user", later, metadata={"run_id": "other-run", "message_id": "m-new"}
        ),
    )
    runner = SessionRunner(
        memory_store=store,
        transcript_projector=TranscriptProjector(runs),
        max_history_turns=20,
    )
    records = await store.get_recent(session, limit=20)
    rows = await runner._build_history_context(
        session, records, capabilities=ModelCapabilities(tool_calling=True)
    )
    output = [x.content for x in rows if x.role == "user"]
    assert output == [first, later]


@pytest.mark.parametrize("size", [8, 5000])
@pytest.mark.parametrize("failed", [False, True])
def test_parallel_tools_keep_status(size, failed):
    b = ContextBuilder(
        budget=ContextBudget(max_tokens=720, reserved_tokens=0),
        tokenizer=CharacterEstimateTokenizer(),
    )
    loop = AgentLoop(provider=Mock(), context_builder=b)
    raw = [ToolCall(str(i), "sample", {}) for i in range(4)]
    calls = [
        {
            "id": call.call_id,
            "type": "function",
            "function": {"name": "sample", "arguments": "{}"},
        }
        for call in raw
    ]
    request = ContextMessage(role="user", content="new question", source="user_input")
    ask = ContextMessage(
        role="assistant", source="assistant", content="", metadata={"tool_calls": calls}
    )
    answers = [
        loop._build_tool_message(
            tool_call=c,
            phase="completed",
            attempt=1,
            result=ToolExecutionResult.error(
                code="io_error", message="x" * size, retryable=True
            )
            if failed
            else ToolExecutionResult.success(output="x" * size),
        )
        for c in raw
    ]
    fit = b._fit_protected_messages(
        prefix_messages=[], protected_messages=[request, ask, *answers]
    )
    tool_rows = [x for x in fit if x.role == "tool"]
    assert len(tool_rows) == 4 and fit[0].content == request.content
    assert b._estimate_tokens(fit) <= b.budget.usable_tokens
    assert [x.metadata["tool_call_id"] for x in tool_rows] == [c.call_id for c in raw]
    for row in tool_rows:
        result = json.loads(row.content)
        assert result["status"] == ("error" if failed else "ok")
        if failed:
            assert result["error"]["code"] == "io_error"


async def test_next_session_gets_a_turn_after_failure(env):
    _, store = env
    for session in ("milky:group:1", "milky:group:2"):
        await store.ensure_session(session)
        await store.append_turn(session, ConversationTurn("user", "synthetic input"))
    runner = SimpleNamespace(memory=store, provider_manager=object())
    scheduler = SchedulerService(
        Mock(), runner=runner, config=SchedulerConfig(memory_dreaming_session_limit=1)
    )
    seen = []

    async def run(session, **kw):
        seen.append(session)
        if session.endswith(":1"):
            await store.update_session_meta(
                session, {"memory_dream_error": "temporary error"}
            )
            return 0
        return 1

    scheduler._dream_session = run
    for _ in range(4):
        await scheduler._run_memory_dreaming_once()
    assert "milky:group:2" in seen


@pytest.mark.parametrize("mode", ["manual", "next-tick"])
async def test_scheduled_index_repair_without_new_dream(env, mode):
    from nahida_bot.agent.storage.embedding import HashEmbeddingProvider

    db, store = env
    provider = HashEmbeddingProvider(dimensions=4)
    add = AsyncMock(side_effect=[RuntimeError("synthetic index outage"), None])
    index = SimpleNamespace(upsert=add)
    await store.append_item(content="embedded locally")
    runner = SimpleNamespace(
        memory=store,
        provider_manager=object(),
        memory_embedding_provider=provider,
        memory_vector_index=index,
    )
    scheduler = SchedulerService(Mock(), runner=runner)
    with pytest.raises(RuntimeError, match="synthetic index outage"):
        await store.embed_items_all_scopes(provider, vector_index=index)
    assert (await db.fetch_one("SELECT indexed FROM memory_embeddings"))[0] == 0
    provider.embed_texts = AsyncMock(
        side_effect=AssertionError("no second embedding needed")
    )
    if mode == "manual":
        await store.embed_items_all_scopes(provider, vector_index=index)
    else:
        await scheduler._run_memory_dreaming_once()
    flag = (await db.fetch_one("SELECT indexed FROM memory_embeddings"))[0]
    assert provider.embed_texts.await_count == 0 and flag == 1 and add.await_count == 2


async def test_retry_after_failure_and_reset(env):
    from nahida_bot.agent.memory.dreaming import dream_failure

    _, store = env
    session = "milky:group:1"
    await store.ensure_session(session)
    await store.append_turn(session, ConversationTurn("user", "pending"))
    await store.update_session_meta(session, dream_failure("failure"))
    assert not await store.list_sessions_pending_dream(limit=1)
    assert "memory_dream_last_turn_id" not in await store.get_session_meta(session)
    await store.update_session_meta(
        session, {"memory_dream_retry_at": "2000-01-01T00:00:00+00:00"}
    )
    assert (await store.list_sessions_pending_dream(limit=1))[0].session_id == session
    await store.update_session_meta(session, dream_failure("failure"))
    await store.clear_session(session)
    await store.append_turn(session, ConversationTurn("user", "after reset"))
    assert (await store.list_sessions_pending_dream(limit=1))[0].session_id == session
