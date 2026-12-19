"""Tests for cross-turn tool transcript replay (agent-loop repair Phase 5).

Covers :mod:`nahida_bot.agent.runtime.transcript` (serialization, pairing
repair, the projector) and the migration 020 ``transcript_json`` column.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nahida_bot.agent.context import ContextMessage, tool_transcript_groups
from nahida_bot.agent.context import truncate_messages_to_window
from nahida_bot.agent.providers import OpenAICompatibleProvider
from nahida_bot.agent.providers._tool_protocol import sanitize_tool_transcript
from nahida_bot.agent.providers.anthropic import AnthropicProvider
from nahida_bot.agent.providers.base import ModelCapabilities
from nahida_bot.agent.runtime.models import AgentRunContext
from nahida_bot.agent.runtime.transcript import (
    TRANSCRIPT_TOOL_OUTPUT_MAX_CHARS,
    TranscriptProjector,
    message_from_dict,
    message_to_dict,
    repair_pairs,
    transcript_to_payload,
)
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.sqlite_agent_run_repo import SQLiteAgentRunStore


# ── message builders mirroring how the loop constructs them ────────────


def _user(text: str) -> ContextMessage:
    return ContextMessage(role="user", source="user_input", content=text)


def _assistant(text: str, *calls: tuple[str, str, dict[str, Any]]) -> ContextMessage:
    metadata: dict[str, Any] | None = None
    if calls:
        metadata = {
            "tool_calls": [
                {"id": call_id, "name": name, "arguments": args}
                for name, call_id, args in calls
            ]
        }
    return ContextMessage(
        role="assistant", source="agent_response", content=text, metadata=metadata
    )


def _tool(
    name: str, call_id: str, output: str = "ok", status: str = "ok"
) -> ContextMessage:
    return ContextMessage(
        role="tool",
        source=f"tool_result:{name}",
        content=json.dumps(
            {"status": status, "output": output, "error": None, "logs": []},
            ensure_ascii=False,
            sort_keys=True,
        ),
        metadata={"tool_call_id": call_id, "tool_name": name},
    )


def _ctx(run_id: str, session_id: str = "sess_1") -> AgentRunContext:
    return AgentRunContext(
        run_id=run_id,
        trace_id=run_id,
        session_id=session_id,
        workspace_id=None,
        provider_id="prov_1",
    )


def test_group_tool_history_bounds_whole_exchanges_including_arguments():
    from nahida_bot.agent.group_reply import bounded_group_exchanges

    pairs = [
        [_assistant("", ("lookup", str(i), {})), _tool("lookup", str(i))]
        for i in range(20)
    ]
    large = [
        _assistant("", ("workspace_write", "large", {"content": "a" * 16000})),
        _tool("workspace_write", "large"),
    ]
    flat = [message for pair in pairs for message in pair]
    assert bounded_group_exchanges(flat) == flat[-12:]
    assert bounded_group_exchanges(flat + large + pairs[0]) == pairs[0]
    assert not bounded_group_exchanges(flat + large)


@pytest.fixture
async def engine():
    eng = DatabaseEngine(":memory:")
    await eng.initialize()
    try:
        yield eng
    finally:
        await eng.close()


@pytest.fixture
async def store(engine):
    return SQLiteAgentRunStore(engine)


async def _seed(
    store: SQLiteAgentRunStore,
    run_id: str,
    *,
    session_id: str = "sess_1",
    started_at: str,
    messages: list[ContextMessage],
) -> None:
    await store.create_run(
        _ctx(run_id, session_id), model="m", api_family="openai", started_at=started_at
    )
    await store.save_transcript(run_id, transcript_to_payload(messages))


# ── migration 020 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_migration_adds_transcript_column_and_bumps_version() -> None:
    eng = DatabaseEngine(":memory:")
    await eng.initialize()
    try:
        cur = await eng.db.execute("SELECT version FROM schema_version")
        # Assert against the live migration count rather than a hard-coded
        # number so adding a migration does not silently break this test.
        from nahida_bot.db.engine import _SCHEMA_MIGRATIONS

        assert int((await cur.fetchone())["version"]) == len(_SCHEMA_MIGRATIONS)

        cols = {
            str(r["name"]) for r in await eng.fetch_all("PRAGMA table_info(agent_runs)")
        }
        assert "transcript_json" in cols

        tables = {
            r["name"]
            for r in await eng.fetch_all(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        # The Phase 1 ledger tables are untouched by migration 020.
        assert {"agent_runs", "agent_run_events", "agent_execution_receipts"} <= tables
    finally:
        await eng.close()


@pytest.mark.asyncio
async def test_migration_idempotent_on_reinit() -> None:
    # A second initialize() on the same engine must not raise "duplicate column".
    eng = DatabaseEngine(":memory:")
    await eng.initialize()
    await eng.close()
    eng2 = DatabaseEngine(":memory:")
    await eng2.initialize()
    try:
        cols = {
            str(r["name"])
            for r in await eng2.fetch_all("PRAGMA table_info(agent_runs)")
        }
        assert "transcript_json" in cols
    finally:
        await eng2.close()


# ── round-trip + provider serialization ────────────────────────────────


@pytest.mark.asyncio
async def test_round_trip_preserves_paired_transcript(store) -> None:
    transcript = [
        _user("check the config"),
        _assistant("reading", ("workspace_read", "call_1", {"path": "config.yaml"})),
        _tool("workspace_read", "call_1", output="debug: true"),
        _assistant("all done", ("exec", "call_2", {"command": "pytest"})),
        _tool("exec", "call_2", output="3 passed"),
        _assistant("tests pass"),
    ]
    await _seed(store, "run_1", started_at="2026-06-25T00:00:00Z", messages=transcript)

    projector = TranscriptProjector(store)
    out = await projector.project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=True)
    )

    roles = [m.role for m in out]
    # user + 2 (assistant+tool) pairs + final assistant
    assert roles == ["user", "assistant", "tool", "assistant", "tool", "assistant"]
    # call ids survive and pair correctly
    assert out[1].metadata["tool_calls"][0]["id"] == "call_1"
    assert out[2].metadata["tool_call_id"] == "call_1"
    assert out[3].metadata["tool_calls"][0]["id"] == "call_2"
    assert out[4].metadata["tool_call_id"] == "call_2"
    # source tagged for log/group recognition
    assert all(m.source.startswith("transcript_replay:run_1") for m in out)


@pytest.mark.asyncio
async def test_projected_output_serializes_for_openai_and_anthropic(store) -> None:
    transcript = [
        _user("run it"),
        _assistant("ok", ("exec", "call_1", {"command": "echo hi"})),
        _tool("exec", "call_1", output="hi"),
        _assistant("done"),
    ]
    await _seed(store, "run_1", started_at="2026-06-25T00:00:00Z", messages=transcript)

    projector = TranscriptProjector(store)
    out = await projector.project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=True)
    )

    # OpenAI Chat Completions: assistant tool_calls + tool role with tool_call_id.
    openai_payload = OpenAICompatibleProvider(
        base_url="https://x", api_key="x", model="m"
    ).serialize_messages(out)
    asst = next(
        p
        for p in openai_payload
        if p.get("role") == "assistant" and p.get("tool_calls")
    )
    assert asst["tool_calls"][0]["function"]["name"] == "exec"
    tool_msg = next(p for p in openai_payload if p.get("role") == "tool")
    assert tool_msg["tool_call_id"] == "call_1"

    # Anthropic Messages: tool_use block on assistant, tool_result block present.
    _, anthropic_payload = AnthropicProvider(
        base_url="https://x", api_key="x", model="claude-test"
    )._serialize_messages_anthropic(out)
    block_types = {
        b.get("type")
        for p in anthropic_payload
        for b in (p.get("content") if isinstance(p.get("content"), list) else [])
    }
    assert "tool_use" in block_types
    assert "tool_result" in block_types


# ── since filter (group dialogue-continuity gate, issue #37) ───────────


@pytest.mark.asyncio
async def test_project_since_drops_runs_started_before_cutoff(store) -> None:
    # Two runs in the same session: an old one and a recent one.
    await _seed(
        store,
        "run_old",
        started_at="2026-06-25T00:00:00Z",
        messages=[_user("old question"), _assistant("old answer")],
    )
    await _seed(
        store,
        "run_recent",
        started_at="2026-06-25T01:30:00Z",
        messages=[_user("recent question"), _assistant("recent answer")],
    )

    projector = TranscriptProjector(store)
    cutoff = datetime.fromisoformat("2026-06-25T01:00:00+00:00")

    filtered = await projector.project(
        "sess_1",
        capabilities=ModelCapabilities(tool_calling=False),
        since=cutoff,
    )
    contents = [m.content for m in filtered]
    assert "recent answer" in contents
    assert "old answer" not in contents

    # Without `since`, both runs are replayed (legacy behavior preserved).
    all_out = await projector.project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=False)
    )
    assert "old answer" in [m.content for m in all_out]


@pytest.mark.asyncio
async def test_project_since_keeps_run_when_started_at_unparseable(store) -> None:
    # A run whose started_at cannot be parsed must be kept (fail-safe),
    # never silently dropped by the since filter.
    await _seed(
        store,
        "run_weird",
        started_at="2026-06-25T00:00:00Z",
        messages=[_user("keep me"), _assistant("ok")],
    )
    # Corrupt the started_at directly to exercise the
    # unparseable branch.
    await store._engine.db.execute(
        "UPDATE agent_runs SET started_at = ? WHERE run_id = ?",
        ("not-a-date", "run_weird"),
    )
    await store._engine.db.commit()

    cutoff = datetime.fromisoformat("2030-01-01T00:00:00+00:00")
    out = await TranscriptProjector(store).project(
        "sess_1",
        capabilities=ModelCapabilities(tool_calling=False),
        since=cutoff,
    )
    assert "ok" in [m.content for m in out]


# ── pairing repair ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_orphan_tool_call_gets_synthetic_result(store) -> None:
    # Interrupted run: assistant emitted a tool call but no result followed.
    transcript = [
        _user("do thing"),
        _assistant("calling", ("exec", "call_1", {"command": "x"})),
    ]
    await _seed(store, "run_1", started_at="2026-06-25T00:00:00Z", messages=transcript)

    out = await TranscriptProjector(store).project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=True)
    )
    roles = [m.role for m in out]
    assert roles == ["user", "assistant", "tool"]
    synthetic = out[2]
    assert synthetic.metadata["tool_call_id"] == "call_1"
    assert synthetic.metadata.get("synthetic") is True
    assert json.loads(synthetic.content)["status"] == "interrupted"


def test_repair_pairs_drops_orphan_tool_result() -> None:
    messages = [
        _tool("exec", "call_orphan", output="stray"),  # no preceding assistant call
        _assistant("hi"),
    ]
    repaired = repair_pairs(messages)
    # orphan result is dropped; the assistant text survives
    assert [m.role for m in repaired] == ["assistant"]
    assert repaired[0].content == "hi"


def test_repair_pairs_keeps_real_result_does_not_synthesize() -> None:
    messages = [
        _assistant("go", ("exec", "call_1", {})),
        _tool("exec", "call_1", output="done"),
    ]
    repaired = repair_pairs(messages)
    assert [m.role for m in repaired] == ["assistant", "tool"]
    assert json.loads(repaired[1].content)["output"] == "done"


# ── capability gating ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_tool_calling_only_summarizes_tool_exchange(store) -> None:
    transcript = [
        _user("run it"),
        _assistant("ok", ("exec", "call_1", {"command": "x"})),
        _tool("exec", "call_1", output="hi"),
        _assistant("the result was hi"),
    ]
    await _seed(store, "run_1", started_at="2026-06-25T00:00:00Z", messages=transcript)

    out = await TranscriptProjector(store).project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=False)
    )
    assert [m.role for m in out] == ["user", "assistant", "assistant"]
    assert out[0].content == "run it"
    assert "Verified execution receipts this turn:" in out[1].content
    assert "call_1" in out[1].content
    assert "exec" in out[1].content
    assert not (out[1].metadata or {}).get("tool_calls")
    assert out[2].content == "the result was hi"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_calling", [False, True])
async def test_runner_merges_external_events_without_duplicating_dialogue(
    store, tool_calling
):
    from nahida_bot.agent.memory.models import ConversationTurn, MemoryRecord
    from nahida_bot.core.session_runner import SessionRunner

    await _seed(
        store,
        "first",
        started_at="2026-06-25T00:00:00Z",
        messages=[_user("用中文"), _assistant("好的")],
    )
    await _seed(
        store,
        "second",
        started_at="2026-06-25T00:02:00Z",
        messages=[_user("继续"), _assistant("完成")],
    )

    def record(i, role, text, source, minute, metadata=None):
        return MemoryRecord(
            i,
            "sess_1",
            ConversationTurn(
                role,
                text,
                source=source,
                metadata=metadata,
                created_at=datetime(2026, 6, 25, 0, minute, tzinfo=UTC),
            ),
        )

    records = [
        record(1, "user", "用中文", "user_input", 0),
        record(2, "assistant", "好的", "agent_response", 0),
        record(3, "system", "后台任务结果", "subagent_completed", 1),
        record(4, "user", "旁听", "group_observation", 1, {"observed_only": True}),
        record(5, "system", "跨会话通知", "cross_session_message", 3),
    ]
    runner = SessionRunner(transcript_projector=TranscriptProjector(store))
    history = await runner._build_history_context(
        "sess_1",
        records,
        capabilities=ModelCapabilities(tool_calling=tool_calling),
    )
    assert [m.content for m in history] == [
        "用中文",
        "好的",
        "后台任务结果",
        "继续",
        "完成",
        "跨会话通知",
    ]
    assert [m.source for m in history if m.role == "system"] == [
        "subagent_completed",
        "cross_session_message",
    ]


@pytest.mark.asyncio
async def test_external_event_cutoff_keeps_tool_groups_atomic(store):
    await _seed(
        store,
        "r",
        started_at="2026-06-25T00:02:00Z",
        messages=[
            _user("查一下"),
            _assistant("查询", ("exec", "c1", {})),
            _tool("exec", "c1"),
        ],
    )
    events = [
        (
            datetime(2026, 6, 25, 0, 0, tzinfo=UTC),
            ContextMessage("system", "old", "external"),
        ),
        (
            datetime(2026, 6, 25, 0, 3, tzinfo=UTC),
            ContextMessage("system", "new", "external"),
        ),
    ]
    history = await TranscriptProjector(store).project(
        "sess_1",
        capabilities=ModelCapabilities(tool_calling=True),
        events=events,
        since=datetime(2026, 6, 25, 0, 1, tzinfo=UTC),
    )
    assert [m.role for m in history] == ["user", "assistant", "tool", "system"]
    assert history[-1].content == "new"


@pytest.mark.asyncio
async def test_runner_window_preserves_newest_oversized_tool_group(store):
    from nahida_bot.core.session_runner import SessionRunner

    await _seed(
        store,
        "r",
        started_at="2026-06-25T00:00:00Z",
        messages=[
            _user("run"),
            _assistant("calling", ("exec", "c1", {}), ("exec", "c2", {})),
            _tool("exec", "c1"),
            _tool("exec", "c2"),
        ],
    )
    runner = SessionRunner(
        transcript_projector=TranscriptProjector(store), max_history_turns=2
    )
    history = await runner._build_history_context(
        "sess_1", [], capabilities=ModelCapabilities(tool_calling=True)
    )
    assert [m.role for m in history] == ["assistant", "tool", "tool"]
    assert history[1].metadata["tool_call_id"] == "c1"
    assert history[2].metadata["tool_call_id"] == "c2"


# ── legacy fallback ────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_group_followup_retains_public_dialogue_and_tool_receipts(
    store, engine, monkeypatch, legacy
):
    from types import SimpleNamespace

    from nahida_bot.agent.loop import LoopEvent
    from nahida_bot.agent.memory.models import ConversationTurn
    from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
    from nahida_bot.core.group_timeline import GroupRunInput
    from nahida_bot.core.session_runner import SessionRunner
    from nahida_bot_sdk.messaging import InboundMessage, MessageContext

    session = "milky:group:123:thread"
    memory = SQLiteMemoryStore(engine)
    await memory.ensure_session(session)
    started = datetime.now(UTC) - timedelta(minutes=47)
    written = started + timedelta(minutes=1)
    # The SQLite store stamps incoming rows at persistence, just after the run.
    monkeypatch.setattr(
        "nahida_bot.db.repositories.sqlite_memory_repo._utc_now_iso",
        lambda: written.isoformat(),
    )
    await memory.update_session_meta(
        session, {"history_reset_at": (started - timedelta(hours=1)).isoformat()}
    )
    for role, text, source in [
        ("user", "save our game roster", "user_input"),
        ("assistant", "roster saved", "group_delivery"),
    ]:
        await memory.append_turn(
            session,
            ConversationTurn(
                role,
                text,
                source,
                metadata={
                    "message_id": "roster-request"
                    if role == "user"
                    else "roster-answer"
                },
                created_at=written,
            ),
        )
    # More observations than the underlying recent-row fetch, before the new topic.
    for i in range(65):
        await memory.append_turn(
            session,
            ConversationTurn(
                "user",
                f"old bystander {i}",
                "group_observation",
                metadata={"observed_only": True},
                created_at=written + timedelta(seconds=i + 1),
            ),
        )
    prior_input = _user(
        '<message_context trust="untrusted" role="user">\nmessage_id: roster-request\ntext:\n  save our game roster\n</message_context>'
    )
    messages = [
        prior_input
        if legacy
        else replace(prior_input, metadata={"run_origin": "user_input"}),
        _assistant(
            "",
            ("workspace_write", "wc", {"path": "memory/game-roster.md"}),
            ("memory_read", "mc", {}),
        ),
        _tool("workspace_write", "wc", "written"),
        _tool("memory_read", "mc", "obsolete raw memory"),
        _assistant("unsent draft"),
    ]
    await _seed(
        store,
        "saved",
        session_id=session,
        started_at=started.isoformat(),
        messages=messages,
    )
    for run_id, scope, when in [
        ("before-reset", session, started - timedelta(hours=2)),
        ("other-group", "milky:group:999", written),
        ("future", session, datetime.now(UTC) + timedelta(hours=1)),
        ("other-workspace", session, written),
    ]:
        await _seed(
            store,
            run_id,
            session_id=scope,
            started_at=when.isoformat(),
            messages=messages,
        )
    await engine.execute(
        "UPDATE agent_runs SET workspace_id='elsewhere' WHERE run_id='other-workspace'"
    )
    await engine.db.commit()
    cron = replace(prior_input, metadata={"run_origin": "cron_trigger"})
    await _seed(
        store,
        "internal",
        session_id=session,
        started_at=written.isoformat(),
        messages=[cron, *messages[1:]],
    )
    calls = []

    async def capture(**kwargs):
        calls.append(kwargs)
        yield LoopEvent(type="done", final_response="ok")

    runner = SessionRunner(
        agent_loop=SimpleNamespace(run_stream=capture),
        memory_store=memory,
        transcript_projector=TranscriptProjector(store),
        max_history_turns=4,
        group_context_max_messages=4,
        memory_consolidation_rule_based_enabled=False,
    )

    async def route(runtime):
        runtime.capabilities = ModelCapabilities(tool_calling=True)

    monkeypatch.setattr(runner, "_resolve_session_route", route)
    ctx = MessageContext(
        channel="milky",
        chat_type="group",
        chat_id="123",
        sender_id="someone",
        message_id="request",
    )
    message = InboundMessage(
        platform="milky",
        chat_id="123",
        user_id="someone",
        message_id="request",
        text="群友uid发给我",
        is_group=True,
        raw_event={},
        message_context=ctx,
    )
    async for _ in runner.run_stream(
        user_message=message.text,
        session_id=session,
        system_prompt="",
        message_context=ctx,
        group_input=GroupRunInput((message,)),
    ):
        pass
    prompt = calls[0]["user_message"]
    assert calls[0]["group_reply_first"] is True
    assert "save our game roster" in prompt and prompt.count("roster saved") == 1
    assert "old bystander" not in prompt and "unsent draft" not in prompt
    assert prompt.count('role="current_request"') == 1
    history = calls[0]["history_messages"]
    assert [m.role for m in history] == ["user", "assistant", "tool", "tool"]
    assert {m.source for m in history[1:]} == {"transcript_replay:saved"}
    assert (
        history[1].metadata["tool_calls"][0]["arguments"]["path"]
        == "memory/game-roster.md"
    )
    assert [m.metadata["tool_call_id"] for m in history[2:]] == ["wc", "mc"]
    assert (
        "obsolete raw memory" not in history[3].content
        and "requery_memory" in history[3].content
    )


@pytest.mark.asyncio
async def test_legacy_segment_uses_prior_segment_end_to_replay_first_tool_run(store):
    from nahida_bot.agent.memory.models import ConversationTurn, MemoryRecord
    from nahida_bot.core.session_runner import SessionRunner
    from nahida_bot_sdk.messaging import MessageContext

    started = datetime.now(UTC) - timedelta(minutes=3)
    written = started + timedelta(minutes=1)
    earlier = started - timedelta(hours=2)
    for rid, at in [("stale", earlier), ("first", started)]:
        await _seed(
            store,
            rid,
            started_at=at.isoformat(),
            messages=[
                _user("save"),
                _assistant("", ("workspace_write", rid, {})),
                _tool("workspace_write", rid),
            ],
        )
    records = [
        MemoryRecord(
            i,
            "sess_1",
            ConversationTurn("user", "save", source="user_input", created_at=at),
        )
        for i, at in enumerate([earlier, written], 1)
    ]
    runner = SessionRunner(transcript_projector=TranscriptProjector(store))
    history = await runner._build_history_context(
        "sess_1",
        records,
        capabilities=ModelCapabilities(tool_calling=True),
        message_context=MessageContext(
            chat_type="group", timestamp=datetime.now(UTC).timestamp()
        ),
    )
    assert {m.source for m in history} == {"transcript_replay:first"}
    assert history[-1].metadata["tool_call_id"] == "first"


@pytest.mark.asyncio
async def test_no_transcripts_returns_empty(store) -> None:
    out = await TranscriptProjector(store).project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=True)
    )
    assert out == []


@pytest.mark.asyncio
async def test_null_transcript_excluded(store) -> None:
    # A run row with no transcript (legacy / flag was off) must be excluded.
    await store.create_run(
        _ctx("run_legacy"),
        model="m",
        api_family="openai",
        started_at="2026-06-25T00:00:00Z",
    )
    runs = await store.list_recent_transcripts("sess_1")
    assert runs == []


@pytest.mark.asyncio
async def test_multiple_runs_ordered_oldest_first(store) -> None:
    await _seed(
        store,
        "run_new",
        started_at="2026-06-25T10:00:00Z",
        messages=[_user("late"), _assistant("late ans")],
    )
    await _seed(
        store,
        "run_old",
        started_at="2026-06-25T09:00:00Z",
        messages=[_user("early"), _assistant("early ans")],
    )
    out = await TranscriptProjector(store).project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=True)
    )
    # oldest run first
    assert out[0].content == "early"
    assert out[-1].content == "late ans"


# ── atomic grouping (regression lock for budget trim) ──────────────────


@pytest.mark.asyncio
async def test_projected_transcript_forms_atomic_group(store) -> None:
    transcript = [
        _user("go"),
        _assistant("calling", ("exec", "call_1", {}), ("exec", "call_2", {})),
        _tool("exec", "call_1"),
        _tool("exec", "call_2"),
        _assistant("done"),
    ]
    await _seed(store, "run_1", started_at="2026-06-25T00:00:00Z", messages=transcript)
    out = await TranscriptProjector(store).project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=True)
    )

    groups = tool_transcript_groups(out)
    # The assistant(tool_calls) + its 2 tool results must be a single group so
    # _sliding_window_with_suffix cannot split them across a budget boundary.
    group_sizes = [len(g) for g in groups]
    assert 3 in group_sizes  # assistant + 2 tools grouped atomically


# ── output capping ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_tool_output_capped_at_write_and_read(store) -> None:
    big = "x" * 10_000
    transcript = [
        _user("go"),
        _assistant("go", ("exec", "call_1", {})),
        _tool("exec", "call_1", output=big),
        _assistant("done"),
    ]
    await _seed(store, "run_1", started_at="2026-06-25T00:00:00Z", messages=transcript)

    # Stored payload is capped.
    rows = await store.list_recent_transcripts("sess_1")
    stored = json.loads(rows[0]["transcript_json"])
    tool_stored = next(m for m in stored if m["role"] == "tool")
    assert len(tool_stored["content"]) <= TRANSCRIPT_TOOL_OUTPUT_MAX_CHARS + 30

    # Projected output is also capped.
    out = await TranscriptProjector(store).project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=True)
    )
    tool_msg = next(m for m in out if m.role == "tool")
    assert len(tool_msg.content) <= TRANSCRIPT_TOOL_OUTPUT_MAX_CHARS + 30


# ── serialization symmetry ─────────────────────────────────────────────


def test_message_to_dict_round_trip() -> None:
    msg = _assistant("hi", ("exec", "call_1", {"command": "echo"}))
    decoded = message_from_dict(message_to_dict(msg))
    assert decoded.role == msg.role
    assert decoded.content == msg.content
    assert decoded.metadata == msg.metadata


# ── shared tool-transcript sanitization + truncation ────────────────────
#
# Regression coverage for the minimax ``provider_bad_response`` 400: an orphan
# tool_result (its tool_use dropped by a window cut) must never reach either
# provider family's wire format.


def test_sanitize_drops_orphan_tool_result() -> None:
    messages = [_tool("exec", "orphan"), _assistant("hi")]
    sanitized = sanitize_tool_transcript(messages, provider_name="test")
    assert [m.role for m in sanitized] == ["assistant"]


def test_sanitize_drops_incomplete_group() -> None:
    # Assistant declared 3 calls but only 2 results follow → whole group drops.
    messages = [
        _assistant(
            "go",
            ("exec", "c1", {}),
            ("exec", "c2", {}),
            ("exec", "c3", {}),
        ),
        _tool("exec", "c1"),
        _tool("exec", "c2"),
    ]
    sanitized = sanitize_tool_transcript(messages, provider_name="test")
    assert sanitized == []


def test_sanitize_keeps_complete_group() -> None:
    messages = [
        _assistant(
            "go",
            ("exec", "c1", {}),
            ("exec", "c2", {}),
            ("exec", "c3", {}),
        ),
        _tool("exec", "c1"),
        _tool("exec", "c2"),
        _tool("exec", "c3"),
    ]
    sanitized = sanitize_tool_transcript(messages, provider_name="test")
    assert [m.role for m in sanitized] == ["assistant", "tool", "tool", "tool"]
    # Order preserved: assistant then its results in declared order.
    assert sanitized[0].metadata["tool_calls"][0]["id"] == "c1"


def test_anthropic_serialize_never_emits_empty_tool_use_id() -> None:
    # An orphan tool_result fed straight to the Anthropic serializer must be
    # dropped, never emitted with an empty tool_use_id (that triggers 2013).
    messages = [
        _tool("exec", "orphan"),
        _assistant("hi"),
    ]
    _, payload = AnthropicProvider(
        base_url="https://x", api_key="x", model="claude-test"
    )._serialize_messages_anthropic(messages)
    tool_use_ids = {
        b.get("tool_use_id")
        for p in payload
        for b in (p.get("content") if isinstance(p.get("content"), list) else [])
        if isinstance(b, dict) and b.get("type") == "tool_result"
    }
    assert "" not in tool_use_ids
    assert tool_use_ids == set()  # the orphan was dropped entirely


@pytest.mark.asyncio
async def test_truncated_window_then_serialize_has_no_orphan(store) -> None:
    # Full-path regression: a multi-run history where a 6-parallel-call
    # assistant turn sits at the window boundary. After pair-aware truncation
    # + provider sanitization, neither provider sees an orphan tool id.
    multi_call_turn = [
        _assistant(
            "spawning",
            *(
                ("agent_spawn", f"call_function_tc44cz7oj9vn_{n}", {})
                for n in range(1, 7)
            ),
        )
    ] + [_tool("agent_spawn", f"call_function_tc44cz7oj9vn_{n}") for n in range(1, 7)]
    transcript = [_user("go"), *multi_call_turn, _assistant("done")]
    await _seed(
        store, "run_multi", started_at="2026-06-29T00:00:00Z", messages=transcript
    )

    replay = await TranscriptProjector(store).project(
        "sess_1", capabilities=ModelCapabilities(tool_calling=True)
    )
    # Pad with filler so the window cut lands inside the multi-call turn.
    padded = [_user(f"filler {i}") for i in range(210)] + replay
    window = truncate_messages_to_window(padded, 200)

    # Every tool result in the window is answerable by an assistant in it.
    declared: set[str] = set()
    for m in window:
        if m.role == "assistant" and isinstance(m.metadata, dict):
            raw = m.metadata.get("tool_calls")
            if isinstance(raw, list):
                for tc in raw:
                    if isinstance(tc, dict) and isinstance(tc.get("id"), str):
                        declared.add(tc["id"])
    for m in window:
        if m.role == "tool" and isinstance(m.metadata, dict):
            assert m.metadata.get("tool_call_id") in declared

    # And both provider wire formats stay orphan-free.
    openai_payload = OpenAICompatibleProvider(
        base_url="https://x", api_key="x", model="m"
    ).serialize_messages(window)
    openai_call_ids = {
        p.get("tool_call_id") for p in openai_payload if p.get("role") == "tool"
    }
    assert "" not in openai_call_ids

    _, anthropic_payload = AnthropicProvider(
        base_url="https://x", api_key="x", model="claude-test"
    )._serialize_messages_anthropic(window)
    anthropic_tool_use_ids = {
        b.get("tool_use_id")
        for p in anthropic_payload
        for b in (p.get("content") if isinstance(p.get("content"), list) else [])
        if isinstance(b, dict) and b.get("type") == "tool_result"
    }
    assert "" not in anthropic_tool_use_ids
