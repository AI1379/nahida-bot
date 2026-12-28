"""Tests for cron scheduler persistence and execution semantics."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import aiosqlite
import pytest

from nahida_bot.agent.context import ContextBuilder, ContextMessage
from nahida_bot.agent.loop import AgentRunResult, LoopEvent
from nahida_bot.agent.memory.models import ConversationTurn
from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
from nahida_bot.agent.providers.base import (
    ChatProvider,
    ProviderResponse,
    ToolDefinition,
)
from nahida_bot.agent.providers.manager import ProviderManager, ProviderSlot
from nahida_bot.agent.providers.router import ModelRouter
from nahida_bot.agent.tokenization import Tokenizer
from nahida_bot.core.chat_address import ChatAddress
from nahida_bot.core.events import (
    EventBus,
    EventContext,
    SchedulerNotification,
    SchedulerNotificationPayload,
)
from nahida_bot.core.session_runner import SessionRunner
from nahida_bot.db.engine import DatabaseEngine, _SCHEMA_MIGRATIONS
from nahida_bot.plugins.base import OutboundMessage
from nahida_bot.scheduler.models import CronJob, SchedulerConfig
from nahida_bot.scheduler.repository import CronRepository
from nahida_bot.scheduler.service import SchedulerService


async def _repo() -> tuple[DatabaseEngine, CronRepository]:
    engine = DatabaseEngine(":memory:")
    await engine.initialize()
    return engine, CronRepository(engine)


def _job(*, job_id: str = "job1", next_fire_at: str | None = None) -> CronJob:
    now = datetime.now(UTC).isoformat()
    return CronJob(
        job_id=job_id,
        platform="telegram",
        chat_id="c1",
        session_key="telegram:private:c1",
        prompt="say hi",
        mode="once",
        fire_at=next_fire_at or now,
        interval_seconds=None,
        cron_expression=None,
        max_runs=None,
        run_count=0,
        is_active=True,
        created_at=now,
        next_fire_at=next_fire_at or now,
        last_fired_at=None,
        workspace_id=None,
        chat_type="private",
    )


def _address() -> ChatAddress:
    return ChatAddress(channel="telegram", target_type="private", target_id="c1")


@pytest.mark.asyncio
async def test_script_job_rechecks_authorization_at_execution(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from nahida_bot.core.authorization_config import AuthorizationConfig
    from nahida_bot.identity.authorization import AuthorizationGate, NotAuthorized
    from nahida_bot.identity.risk_review import RiskVerdict
    from nahida_bot.scheduler.script_executor import ScriptExecutionResult

    actor = "telegram:user:123"
    review = AsyncMock(
        return_value=RiskVerdict(verdict="allow", reason="ordinary script", evidence="")
    )
    gate = AuthorizationGate(
        policy=AuthorizationConfig(mode="relaxed"),
        reviewer=SimpleNamespace(review=review),
    )
    execute = AsyncMock(return_value=ScriptExecutionResult("python check.py", "", 0))
    monkeypatch.setattr("nahida_bot.scheduler.service.execute_script", execute)
    service = SchedulerService(MagicMock(), authorization=gate)
    job = replace(
        _job(),
        executor_type="script_then_agent",
        script_command="python check.py",
        sender_account_key=actor,
    )
    await service._execute_fire(job)
    execute.assert_awaited_once()
    assert review.call_args.args[0].chat_address == job.session_key
    gate.policy = AuthorizationConfig(mode="standard")
    with pytest.raises(NotAuthorized):
        await service._execute_fire(job)
    assert execute.await_count == 1


class _Agent:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0
        self.last_kwargs: dict[str, object] = {}

    async def run(self, **kwargs: object) -> object:
        return await self._collect(self.run_stream(**kwargs))

    async def run_stream(self, **kwargs: object) -> Any:
        self.calls += 1
        self.last_kwargs = kwargs
        if self.fail:
            raise RuntimeError("boom")
        yield LoopEvent(type="done", final_response="done", terminal_state="completed")

    @staticmethod
    async def _collect(stream: Any) -> AgentRunResult:
        async for event in stream:
            if event.type == "done":
                return AgentRunResult(
                    final_response=event.final_response or "",
                    assistant_messages=list(event.assistant_messages or []),
                    tool_messages=list(event.tool_messages or []),
                    steps=event.steps,
                    trace_id=event.trace_id,
                    error=event.error,
                )
        return AgentRunResult(final_response="")


class _DreamProvider(ChatProvider):
    name = "dream"
    api_family = "openai-completions"

    def __init__(self) -> None:
        self.calls = 0
        self.model: str | None = None

    @property
    def tokenizer(self) -> Tokenizer | None:
        return None

    async def _chat_impl(
        self,
        *,
        messages: list[ContextMessage],
        tools: list[ToolDefinition] | None = None,
        timeout_seconds: float | None = None,
        model: str | None = None,
    ) -> ProviderResponse:
        self.calls += 1
        self.model = model
        return ProviderResponse(
            content="""{
              "add": [
                {
                  "kind": "preference",
                  "subject": {"kind": "account", "id": "milky:user:alice"},
                  "evidence_turn_ids": [1],
                  "title": "语言偏好",
                  "content": "用户偏好用中文讨论项目实现。",
                  "confidence": 0.9,
                  "importance": 0.8,
                  "evidence": "用户要求用中文继续讨论。"
                }
              ],
              "archive": []
            }"""
        )


class _Channel:
    def __init__(self) -> None:
        self.sent: list[tuple[str, OutboundMessage]] = []

    async def send_message(self, chat_id: str, message: OutboundMessage) -> str:
        self.sent.append((chat_id, message))
        return "m1"


class _Channels:
    def __init__(self, channel: _Channel) -> None:
        self.channel = channel

    def get(self, platform: str) -> _Channel | None:
        if platform == "telegram":
            return self.channel
        return None


def _make_service(
    engine: DatabaseEngine,
    repo: CronRepository,
    *,
    agent: Any = None,
    channel: _Channel | None = None,
    config: SchedulerConfig | None = None,
    message_delivery_store: Any = None,
    event_bus: EventBus | None = None,
) -> SchedulerService:
    runner = SessionRunner(agent_loop=cast(Any, agent))
    return SchedulerService(
        repo,
        runner=runner,
        channel_registry=cast(Any, _Channels(channel)) if channel else None,
        message_delivery_store=message_delivery_store,
        event_bus=event_bus,
        config=config,
    )


@pytest.mark.asyncio
async def test_fire_job_does_not_automatically_notify_desktop() -> None:
    engine, repo = await _repo()
    app = cast(Any, object())
    event_bus = EventBus(
        EventContext(app=app, settings=None, logger=cast(Any, MagicMock()))
    )
    notifications: list[SchedulerNotificationPayload] = []

    async def capture(event: SchedulerNotification, ctx: Any) -> None:
        notifications.append(event.payload)

    event_bus.subscribe(SchedulerNotification, capture)
    service = _make_service(
        engine,
        repo,
        agent=_Agent(),
        channel=_Channel(),
        event_bus=event_bus,
    )
    job = replace(
        _job(),
        created_from_session_id="telegram:private:c1",
    )
    await repo.insert_job(job)
    try:
        await service._fire_job(job)
    finally:
        await engine.close()

    assert notifications == []


@pytest.mark.asyncio
async def test_claim_due_jobs_is_atomic_and_hides_claimed_jobs() -> None:
    engine, repo = await _repo()
    try:
        due_at = datetime.now(UTC).isoformat()
        await repo.insert_job(_job(next_fire_at=due_at))

        first = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=10)
        second = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=10)

        assert [j.job_id for j in first] == ["job1"]
        assert second == []
        stored = await repo.get_job("job1")
        assert stored is not None
        assert stored.claimed_at is not None
        assert stored.run_count == 0
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fire_job_completes_once_job_after_success() -> None:
    engine, repo = await _repo()
    try:
        await repo.insert_job(_job())
        claimed = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)
        channel = _Channel()
        service = _make_service(
            engine,
            repo,
            agent=_Agent(),
            channel=channel,
            config=SchedulerConfig(job_timeout_seconds=1),
        )

        await service._fire_job(claimed[0])

        stored = await repo.get_job("job1")
        assert stored is not None
        assert stored.is_active is False
        assert stored.claimed_at is None
        assert stored.run_count == 1
        assert channel.sent[0][1].text == "done"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_script_executor_success_skips_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, repo = await _repo()
    from unittest.mock import AsyncMock
    from nahida_bot.core.exec_runner import ExecResult, ExecRunner

    run = AsyncMock(return_value=ExecResult(0, stdout="handled"))
    monkeypatch.setattr(ExecRunner, "run", run)
    agent = _Agent()
    job = replace(
        _job(),
        executor_type="script_then_agent",
        script_command="/opt/check/.venv/bin/python /opt/check/main.py",
        script_working_dir="/opt/check",
    )
    await repo.insert_job(job)
    try:
        service = _make_service(engine, repo, agent=agent)
        await service._fire_job(job)

        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.run_count == 1
        assert stored.is_active is False
        assert agent.calls == 0
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_script_executor_failure_passes_context_to_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, repo = await _repo()
    from unittest.mock import AsyncMock
    from nahida_bot.core.exec_runner import ExecResult, ExecRunner

    run = AsyncMock(
        return_value=ExecResult(
            2,
            stdout='{"ok": false}',
            stderr="HTTP 503 from local send API",
            termination_reason="exit_error",
        )
    )
    monkeypatch.setattr(ExecRunner, "run", run)
    agent = _Agent()
    channel = _Channel()
    job = replace(
        _job(),
        executor_type="script_then_agent",
        script_command="/opt/check/.venv/bin/python /opt/check/main.py",
    )
    await repo.insert_job(job)
    try:
        service = _make_service(engine, repo, agent=agent, channel=channel)
        await service._fire_job(job)

        assert agent.calls == 1
        history = cast(list[ContextMessage], agent.last_kwargs["history_messages"])
        fallback = next(
            message.content
            for message in history
            if "script_execution_context" in message.content
        )
        assert '"return_code": 2' in fallback
        assert "HTTP 503 from local send API" in fallback
        assert "partial external side effects" in fallback
        assert channel.sent[0][1].text == "done"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_script_executor_timeout_falls_back_to_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, repo = await _repo()
    from unittest.mock import AsyncMock
    from nahida_bot.core.exec_runner import ExecResult, ExecRunner

    run = AsyncMock(return_value=ExecResult(1, termination_reason="timeout"))
    monkeypatch.setattr(ExecRunner, "run", run)
    agent = _Agent()
    job = replace(
        _job(),
        executor_type="script_then_agent",
        script_command="slow-script",
        script_timeout_seconds=0.01,  # type: ignore[arg-type]
    )
    await repo.insert_job(job)
    try:
        service = _make_service(engine, repo, agent=agent)
        await service._fire_job(job)

        run.assert_awaited_once()
        assert agent.calls == 1
        history = cast(list[ContextMessage], agent.last_kwargs["history_messages"])
        fallback = next(
            message.content
            for message in history
            if "script_execution_context" in message.content
        )
        assert '"timed_out": true' in fallback
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_executor_migration_defaults_existing_jobs_to_agent(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cron-executor-migration.sqlite3"
    db = await aiosqlite.connect(db_path)
    await db.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    for migration in _SCHEMA_MIGRATIONS[:27]:
        await db.executescript(migration)
    await db.execute("INSERT INTO schema_version (version) VALUES (27)")
    # Simulate a process that added the first executor column and then stopped.
    await db.execute(
        "ALTER TABLE cron_jobs ADD COLUMN executor_type TEXT NOT NULL DEFAULT 'agent'"
    )
    await db.execute(
        """
        INSERT INTO cron_jobs (
            job_id, platform, chat_id, session_key, prompt, mode,
            run_count, is_active, created_at, next_fire_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "legacy-job",
            "telegram",
            "c1",
            "telegram:private:c1",
            "legacy prompt",
            "interval",
            0,
            1,
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:02:00+00:00",
        ),
    )
    await db.commit()
    await db.close()

    engine = DatabaseEngine(db_path)
    await engine.initialize()
    try:
        row = await engine.fetch_one(
            "SELECT executor_type, script_command, script_working_dir, "
            "script_timeout_seconds FROM cron_jobs WHERE job_id = ?",
            ("legacy-job",),
        )
        assert row is not None
        assert row["executor_type"] == "agent"
        assert row["script_command"] == ""
        assert row["script_working_dir"] == ""
        assert row["script_timeout_seconds"] == 30
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fire_job_sends_typed_chat_address_and_records_delivery() -> None:
    from nahida_bot.db.repositories.sqlite_message_delivery_repo import (
        SQLiteMessageDeliveryStore,
    )

    engine, repo = await _repo()
    try:
        # Muting inbound triggers must not prevent a scheduled notification.
        from nahida_bot.db.repositories.sqlite_chat_mute_repo import (
            SQLiteChatMuteRepository,
        )

        await SQLiteChatMuteRepository(engine).set_until(
            "telegram:private:c1",
            10_000_000_000,
            "telegram:user:u1",
            0,
        )
        store = SQLiteMessageDeliveryStore(engine)
        agent = _Agent()
        channel = _Channel()
        job = replace(
            _job(),
            created_by_user_id="u1",
            created_from_session_id="telegram:private:c1:abc",
            created_from_chat_address="telegram:private:c1",
        )
        service = _make_service(
            engine,
            repo,
            agent=agent,
            channel=channel,
            config=SchedulerConfig(job_timeout_seconds=1),
            message_delivery_store=store,
        )

        await service._fire_job(job)

        assert channel.sent[0][0] == "c1"
        assert channel.sent[0][1].extra["chat_address"] == "telegram:private:c1"
        visible_user_message = str(agent.last_kwargs["user_message"])
        assert "cron_trigger" in visible_user_message
        assert "u1" in visible_user_message
        deliveries = await store.list_for_target("telegram:private:c1")
        assert len(deliveries) == 1
        assert deliveries[0].source == "scheduler_cron"
        assert deliveries[0].source_session_id == "telegram:private:c1:abc"
        assert deliveries[0].metadata["job_id"] == "job1"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_main_cron_prefers_created_from_session_id_over_active_session() -> None:
    class _Runner:
        has_agent = True

        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        async def run(self, **kwargs: Any) -> AgentRunResult:
            self.kwargs = kwargs
            return AgentRunResult(final_response="")

    class _Router:
        def get_active_session_id(self, address: ChatAddress) -> str:
            return "telegram:private:c1:active"

    engine, repo = await _repo()
    try:
        runner = _Runner()
        service = SchedulerService(
            repo,
            runner=cast(Any, runner),
            message_router=cast(Any, _Router()),
            config=SchedulerConfig(job_timeout_seconds=1),
        )
        job = replace(
            _job(),
            created_from_session_id="telegram:private:c1:creator-session",
        )

        await service._execute_fire(job)

        assert runner.kwargs["session_id"] == "telegram:private:c1:creator-session"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fire_job_failure_releases_claim_for_retry_without_counting_run() -> None:
    engine, repo = await _repo()
    try:
        await repo.insert_job(_job())
        claimed = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)
        channel = _Channel()
        service = _make_service(
            engine,
            repo,
            agent=_Agent(fail=True),
            channel=channel,
            config=SchedulerConfig(
                job_timeout_seconds=1,
                failure_retry_seconds=60,
                max_consecutive_failures=3,
            ),
        )

        await service._fire_job(claimed[0])

        stored = await repo.get_job("job1")
        assert stored is not None
        assert stored.is_active is True
        assert stored.claimed_at is None
        assert stored.run_count == 0
        assert stored.failure_count == 1
        assert stored.last_error is not None
        assert "RuntimeError" in stored.last_error
        assert "boom" in stored.last_error
        # Background failures stay observable in job state, without unsolicited messages.
        assert channel.sent == []
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fire_job_emits_fired_event_after_success() -> None:
    engine, repo = await _repo()
    try:
        await repo.insert_job(_job())
        claimed = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)
        service = _make_service(
            engine,
            repo,
            agent=_Agent(),
            channel=_Channel(),
            config=SchedulerConfig(job_timeout_seconds=1),
        )
        events: list[tuple[str, str, dict[str, Any]]] = []

        async def on_job_event(event_type: str, job_id: str, **kwargs: Any) -> None:
            events.append((event_type, job_id, kwargs))

        service.on_job_event = on_job_event

        await service._fire_job(claimed[0])

        assert events == [("fired", "job1", {"success": True})]
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fire_job_emits_failed_event_after_failure() -> None:
    engine, repo = await _repo()
    try:
        await repo.insert_job(_job())
        claimed = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)
        service = _make_service(
            engine,
            repo,
            agent=_Agent(fail=True),
            channel=_Channel(),
            config=SchedulerConfig(job_timeout_seconds=1),
        )
        events: list[tuple[str, str, dict[str, Any]]] = []

        async def on_job_event(event_type: str, job_id: str, **kwargs: Any) -> None:
            events.append((event_type, job_id, kwargs))

        service.on_job_event = on_job_event

        await service._fire_job(claimed[0])

        assert len(events) == 1
        event_type, job_id, kwargs = events[0]
        assert event_type == "failed"
        assert job_id == "job1"
        assert kwargs["success"] is False
        assert kwargs["error"] == "boom"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_scheduler_runs_memory_dreaming_as_internal_periodic_job() -> None:
    engine = DatabaseEngine(":memory:")
    await engine.initialize()
    try:
        memory = SQLiteMemoryStore(engine)
        await memory.ensure_session("milky:group:100", workspace_id="default")
        await memory.append_turn(
            "milky:group:100",
            ConversationTurn(
                role="user",
                content="我们之后继续用中文讨论这个项目的实现。",
                source="user_input",
                metadata={"message_context": {"sender_id": "alice"}},
            ),
        )
        await memory.append_turn(
            "milky:group:100",
            ConversationTurn(
                role="assistant",
                content="好的，之后默认用中文讨论。",
                source="agent_response",
            ),
        )
        provider = _DreamProvider()
        pm = ProviderManager(
            [
                ProviderSlot(
                    id="dream",
                    provider=provider,
                    context_builder=ContextBuilder(),
                    default_model="dream-model",
                    available_models=["dream-model"],
                )
            ],
            default_id="dream",
        )
        router = ModelRouter(pm)
        runner = SessionRunner(
            memory_store=memory,
            provider_manager=pm,
            model_router=router,
        )
        service = SchedulerService(
            CronRepository(engine),
            runner=runner,
            config=SchedulerConfig(
                memory_dreaming_enabled=True,
                memory_dreaming_recent_turn_limit=10,
                memory_dreaming_model="dream-model",
            ),
        )

        applied = await service._run_memory_dreaming_once()
        repeated = await service._run_memory_dreaming_once()
        results = await memory.search_items(
            "中文讨论", scope_type="chat", scope_id="milky:group:100"
        )
        meta = await memory.get_session_meta("milky:group:100")

        assert applied == 1
        assert repeated == 0
        assert provider.calls == 1
        assert provider.model == "dream-model"
        assert results
        assert int(meta["memory_dream_last_turn_id"]) >= 2
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_update_and_delete_job() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        fire_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        job = await service.create_job(
            address=_address(),
            prompt="old",
            mode="once",
            fire_at=fire_at,
        )

        updated = await service.update_job(
            job.job_id,
            prompt="new",
            mode="interval",
            interval_seconds=120,
            max_runs=2,
        )
        assert updated.prompt == "new"
        assert updated.mode == "interval"
        assert updated.interval_seconds == 120
        assert updated.max_runs == 2

        assert await service.delete_job(job.job_id) is True
        assert await service.get_job(job.job_id) is None
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_inactive_job_can_be_updated_and_activated() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        job = await service.create_job(
            address=_address(),
            prompt="old",
            mode="interval",
            interval_seconds=120,
        )
        assert await service.cancel_job(job.job_id) is True

        updated = await service.update_job(job.job_id, prompt="new")
        assert updated.is_active is False
        assert updated.prompt == "new"

        activated = await service.activate_job(job.job_id)
        assert activated.is_active is True
        assert activated.prompt == "new"
        assert datetime.fromisoformat(activated.next_fire_at) > datetime.now(UTC)
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_update_job_changes_session_mode_and_name() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        job = await service.create_job(
            address=_address(),
            prompt="test",
            mode="interval",
            interval_seconds=120,
            session_mode="main",
        )

        named = await service.update_job(
            job.job_id,
            session_mode="named",
            session_name="daily-summary",
        )
        assert named.session_mode == "named"
        assert named.session_name == "daily-summary"

        main = await service.update_job(job.job_id, session_mode="main")
        assert main.session_mode == "main"
        assert main.session_name is None
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_update_job_switches_executor_and_clears_script_settings() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        job = await service.create_job(
            address=_address(),
            prompt="Fallback prompt",
            mode="interval",
            interval_seconds=120,
        )

        scripted = await service.update_job(
            job.job_id,
            executor_type="script_then_agent",
            script_command="/opt/check/.venv/bin/python /opt/check/main.py",
            script_working_dir="/opt/check",
            script_timeout_seconds=20,
        )
        assert scripted.executor_type == "script_then_agent"
        assert scripted.script_command.endswith("main.py")
        assert scripted.script_working_dir == "/opt/check"
        assert scripted.script_timeout_seconds == 20

        agent = await service.update_job(job.job_id, executor_type="agent")
        assert agent.executor_type == "agent"
        assert agent.script_command == ""
        assert agent.script_working_dir == ""
        assert agent.script_timeout_seconds == 30
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_script_executor_requires_command() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        with pytest.raises(ValueError, match="script_command is required"):
            await service.create_job(
                address=_address(),
                prompt="Fallback prompt",
                mode="interval",
                interval_seconds=120,
                executor_type="script_then_agent",
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_update_job_named_session_requires_valid_name() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        job = await service.create_job(
            address=_address(),
            prompt="test",
            mode="interval",
            interval_seconds=120,
        )

        with pytest.raises(ValueError, match="session_name is required"):
            await service.update_job(job.job_id, session_mode="named")

        with pytest.raises(ValueError, match="letters, digits"):
            await service.update_job(
                job.job_id,
                session_mode="named",
                session_name="bad name!",
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_stale_claims_recovered_on_start() -> None:
    engine, repo = await _repo()
    try:
        # Insert a job and simulate a stale claim
        await repo.insert_job(_job())
        await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)

        # Verify the claim was set in the DB
        stored = await repo.get_job("job1")
        assert stored is not None
        assert stored.claimed_at is not None

        # Starting the service should release the stale claim
        service = _make_service(engine, repo)
        await service.start()
        await service.stop()

        stored = await repo.get_job("job1")
        assert stored is not None
        assert stored.claimed_at is None
        assert stored.is_active is True
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_stale_once_job_is_retired_without_firing() -> None:
    engine, repo = await _repo()
    agent = _Agent()
    channel = _Channel()
    events: list[tuple[str, str, dict[str, Any]]] = []

    async def on_event(event_type: str, job_id: str, **kwargs: Any) -> None:
        events.append((event_type, job_id, kwargs))

    try:
        service = _make_service(
            engine,
            repo,
            agent=agent,
            channel=channel,
            config=SchedulerConfig(max_fire_lateness_seconds=300),
        )
        service.on_job_event = on_event
        stale_at = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        job = _job(next_fire_at=stale_at)
        await repo.insert_job(job)
        claimed = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)
        assert len(claimed) == 1

        await service._fire_job(claimed[0])

        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.is_active is False
        assert stored.claimed_at is None
        assert stored.run_count == 0
        assert stored.last_fired_at is None
        assert stored.last_error == "skipped_stale"
        assert agent.calls == 0
        assert channel.sent == []
        assert [(e[0], e[1]) for e in events] == [("skipped", job.job_id)]
        assert events[0][2]["retired"] is True
        assert events[0][2]["lateness_seconds"] >= 7000
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_stale_cron_job_is_rearmed_without_firing() -> None:
    engine, repo = await _repo()
    agent = _Agent()
    channel = _Channel()
    try:
        service = _make_service(
            engine,
            repo,
            agent=agent,
            channel=channel,
            config=SchedulerConfig(max_fire_lateness_seconds=300),
        )
        # Daily 09:00 job whose occurrence came due two hours ago (downtime).
        stale_at = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        job = replace(
            _job(next_fire_at=stale_at),
            mode="cron",
            fire_at=None,
            cron_expression="0 9 * * *",
        )
        await repo.insert_job(job)
        claimed = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)
        assert len(claimed) == 1

        before = datetime.now(UTC)
        await service._fire_job(claimed[0])

        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.is_active is True
        assert stored.claimed_at is None
        assert stored.run_count == 0
        assert stored.last_error is None
        rearmed = datetime.fromisoformat(stored.next_fire_at)
        assert rearmed > before
        assert (rearmed.hour, rearmed.minute) == (9, 0)
        assert agent.calls == 0
        assert channel.sent == []
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_stale_interval_job_is_rearmed_from_now() -> None:
    engine, repo = await _repo()
    agent = _Agent()
    try:
        service = _make_service(
            engine,
            repo,
            agent=agent,
            channel=_Channel(),
            config=SchedulerConfig(max_fire_lateness_seconds=300),
        )
        stale_at = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        job = replace(
            _job(next_fire_at=stale_at),
            mode="interval",
            fire_at=None,
            interval_seconds=600,
        )
        await repo.insert_job(job)
        claimed = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)

        before = datetime.now(UTC)
        await service._fire_job(claimed[0])

        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.is_active is True
        assert stored.run_count == 0
        rearmed = datetime.fromisoformat(stored.next_fire_at)
        # Skipping does not replay the missed day; it schedules one interval out.
        assert timedelta(seconds=595) <= rearmed - before <= timedelta(seconds=605)
        assert agent.calls == 0
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_slightly_late_job_still_fires() -> None:
    engine, repo = await _repo()
    agent = _Agent()
    channel = _Channel()
    try:
        service = _make_service(
            engine,
            repo,
            agent=agent,
            channel=channel,
            config=SchedulerConfig(max_fire_lateness_seconds=300),
        )
        late_at = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
        job = _job(next_fire_at=late_at)
        await repo.insert_job(job)
        claimed = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)

        await service._fire_job(claimed[0])

        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.run_count == 1
        assert stored.is_active is False  # once job completed normally
        assert agent.calls == 1
        assert len(channel.sent) == 1
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_zero_lateness_threshold_disables_stale_skip() -> None:
    engine, repo = await _repo()
    agent = _Agent()
    channel = _Channel()
    try:
        service = _make_service(
            engine,
            repo,
            agent=agent,
            channel=channel,
            config=SchedulerConfig(max_fire_lateness_seconds=0),
        )
        stale_at = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        job = _job(next_fire_at=stale_at)
        await repo.insert_job(job)
        claimed = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)

        await service._fire_job(claimed[0])

        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.run_count == 1
        assert agent.calls == 1
        assert len(channel.sent) == 1
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_cron_mode_creates_and_fires() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        # "every minute" expression — next fire is within a minute
        job = await service.create_job(
            address=_address(),
            prompt="cron test",
            mode="cron",
            cron_expression="* * * * *",
            max_runs=2,
        )
        assert job.mode == "cron"
        assert job.cron_expression == "* * * * *"
        assert job.max_runs == 2
        assert job.is_active is True
        # next_fire_at should be in the future
        next_dt = datetime.fromisoformat(job.next_fire_at)
        assert next_dt > datetime.now(UTC) - timedelta(seconds=1)

        # Simulate a fire: claim, fire, complete — should schedule next
        claimed = await repo.claim_due_jobs(
            (datetime.now(UTC) + timedelta(minutes=1)).isoformat(), limit=1
        )
        assert len(claimed) == 1
        channel = _Channel()
        svc = _make_service(
            engine,
            repo,
            agent=_Agent(),
            channel=channel,
            config=SchedulerConfig(job_timeout_seconds=5),
        )
        await svc._fire_job(claimed[0])
        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.run_count == 1
        assert stored.is_active is True  # still active (max_runs=2, only 1 done)
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_cron_mode_update_and_invalid_expression() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        job = await service.create_job(
            address=_address(),
            prompt="cron test",
            mode="cron",
            cron_expression="0 9 * * *",
        )

        # Update to a different cron expression
        updated = await service.update_job(
            job.job_id,
            cron_expression="0 12 * * 1-5",
        )
        assert updated.cron_expression == "0 12 * * 1-5"
        assert updated.mode == "cron"

        # Invalid cron expression should raise
        with pytest.raises(ValueError, match="Invalid cron expression"):
            await service.create_job(
                address=_address(),
                prompt="bad cron",
                mode="cron",
                cron_expression="not-a-cron",
            )

        # Missing cron_expression should raise
        with pytest.raises(ValueError, match="cron_expression is required"):
            await service.create_job(
                address=_address(),
                prompt="no expr",
                mode="cron",
            )

        with pytest.raises(ValueError, match="standard 5-field syntax"):
            await service.create_job(
                address=_address(),
                prompt="six fields",
                mode="cron",
                cron_expression="* * * * * *",
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_cron_mode_respects_min_interval_config() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(
            engine,
            repo,
            config=SchedulerConfig(min_interval_seconds=120),
        )

        with pytest.raises(ValueError, match="interval must be >= 120 seconds"):
            await service.create_job(
                address=_address(),
                prompt="too often",
                mode="cron",
                cron_expression="* * * * *",
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_quota_enforced_atomically() -> None:
    engine, repo = await _repo()
    try:
        config = SchedulerConfig(max_jobs_per_chat=2)
        service = _make_service(engine, repo, config=config)

        fire_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        await service.create_job(
            address=_address(), prompt="j1", mode="once", fire_at=fire_at
        )
        await service.create_job(
            address=_address(), prompt="j2", mode="once", fire_at=fire_at
        )

        with pytest.raises(ValueError, match="limit reached"):
            await service.create_job(
                address=_address(),
                prompt="j3",
                mode="once",
                fire_at=fire_at,
            )
    finally:
        await engine.close()


# ── Sentinel token tests ──────────────────────────────────────


class _SilentAgent:
    """Agent mock that returns a configurable response."""

    def __init__(self, response: str) -> None:
        self.response = response

    async def run(self, **kwargs: object) -> AgentRunResult:
        return AgentRunResult(
            final_response=self.response,
            assistant_messages=[],
            tool_messages=[],
        )

    async def run_stream(self, **kwargs: object) -> Any:
        yield LoopEvent(type="done", final_response=self.response)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_cron_prefixed_json_sentinel_uses_shared_normalization(enabled):
    engine, repo = await _repo()
    try:
        channel = _Channel()
        service = _make_service(
            engine,
            repo,
            channel=channel,
            agent=_SilentAgent('2026-10-27 00:00 +08\n{"action":"NO_REPLY"}'),
        )
        service._enable_silent_reply = enabled
        job = _job()
        await repo.insert_job(job)
        await service._fire_job(job)
        assert [message.text for _, message in channel.sent] == (
            [] if enabled else ['{"action":"NO_REPLY"}']
        )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_missing_cron_channel_is_recorded_as_failure():
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo, agent=_Agent())
        job = _job()
        await repo.insert_job(job)
        await service._fire_job(job)
        stored = await repo.get_job(job.job_id)
        assert stored.failure_count == 1
        assert stored.run_count == 0
        assert "unavailable" in stored.last_error
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fire_job_no_reply_suppresses_send() -> None:
    engine, repo = await _repo()
    try:
        channel = _Channel()
        agent = _SilentAgent("NO_REPLY")
        service = _make_service(engine, repo, agent=agent, channel=channel)
        job = _job()
        await repo.insert_job(job)

        await service._fire_job(job)

        assert len(channel.sent) == 0
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fire_job_heartbeat_ok_suppresses_send() -> None:
    engine, repo = await _repo()
    try:
        channel = _Channel()
        agent = _SilentAgent("HEARTBEAT_OK")
        service = _make_service(engine, repo, agent=agent, channel=channel)
        job = _job()
        await repo.insert_job(job)

        await service._fire_job(job)

        assert len(channel.sent) == 0
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fire_job_trailing_no_reply_sends_remaining() -> None:
    engine, repo = await _repo()
    try:
        channel = _Channel()
        agent = _SilentAgent("Status ok\nNO_REPLY")
        service = _make_service(engine, repo, agent=agent, channel=channel)
        job = _job()
        await repo.insert_job(job)

        await service._fire_job(job)

        assert len(channel.sent) == 1
        assert channel.sent[0][1].text == "Status ok"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fire_job_sentinel_disabled_sends_raw() -> None:
    engine, repo = await _repo()
    try:
        channel = _Channel()
        agent = _SilentAgent("NO_REPLY")
        service = _make_service(engine, repo, agent=agent, channel=channel, config=None)
        service._enable_silent_reply = False
        job = _job()
        await repo.insert_job(job)

        await service._fire_job(job)

        assert len(channel.sent) == 1
        assert channel.sent[0][1].text == "NO_REPLY"
    finally:
        await engine.close()


# ── Session mode tests ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_job_defaults_to_main_session_mode() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        fire_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        job = await service.create_job(
            address=_address(),
            prompt="test",
            mode="once",
            fire_at=fire_at,
        )
        assert job.session_mode == "main"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_create_job_isolated_session_mode() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        fire_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        job = await service.create_job(
            address=_address(),
            prompt="test",
            mode="once",
            fire_at=fire_at,
            session_mode="isolated",
        )
        assert job.session_mode == "isolated"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_create_job_fresh_session_mode() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        fire_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        job = await service.create_job(
            address=_address(),
            prompt="test",
            mode="once",
            fire_at=fire_at,
            session_mode="fresh",
        )
        assert job.session_mode == "fresh"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_isolated_cron_uses_dedicated_session_id() -> None:
    engine, repo = await _repo()
    try:
        agent = _Agent()
        channel = _Channel()
        runner = SessionRunner(agent_loop=cast(Any, agent))
        service = SchedulerService(
            repo,
            runner=runner,
            channel_registry=cast(Any, _Channels(channel)),
        )

        job = _job()
        job = CronJob(
            job_id=job.job_id,
            platform=job.platform,
            chat_id=job.chat_id,
            session_key=job.session_key,
            prompt=job.prompt,
            mode=job.mode,
            fire_at=job.fire_at,
            interval_seconds=job.interval_seconds,
            cron_expression=job.cron_expression,
            max_runs=job.max_runs,
            run_count=job.run_count,
            is_active=job.is_active,
            created_at=job.created_at,
            next_fire_at=job.next_fire_at,
            last_fired_at=job.last_fired_at,
            workspace_id=job.workspace_id,
            session_mode="isolated",
        )
        await repo.insert_job(job)

        # Capture session_id via a thin wrapper on runner.run
        captured: dict[str, Any] = {}
        original_run = cast(Any, runner.run)

        async def spy_run(**kwargs: Any) -> AgentRunResult:
            captured.update(kwargs)
            return await original_run(**kwargs)

        runner.run = cast(Any, spy_run)

        await service._fire_job(job)

        assert agent.calls == 1
        assert captured.get("session_id") == "telegram:private:c1:cron:job1"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fresh_cron_uses_per_fire_session_id() -> None:
    engine, repo = await _repo()
    try:
        agent = _Agent()
        channel = _Channel()
        runner = SessionRunner(agent_loop=cast(Any, agent))
        service = SchedulerService(
            repo,
            runner=runner,
            channel_registry=cast(Any, _Channels(channel)),
        )

        job = replace(_job(), session_mode="fresh", run_count=4)
        await repo.insert_job(job)

        captured: dict[str, Any] = {}
        original_run = cast(Any, runner.run)

        async def spy_run(**kwargs: Any) -> AgentRunResult:
            captured.update(kwargs)
            return await original_run(**kwargs)

        runner.run = cast(Any, spy_run)

        await service._fire_job(job)

        assert agent.calls == 1
        assert captured.get("session_id") == "telegram:private:c1:cron:job1:fire:5"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_main_cron_uses_chat_session() -> None:
    engine, repo = await _repo()
    try:
        agent = _Agent()
        channel = _Channel()
        runner = SessionRunner(agent_loop=cast(Any, agent))
        service = SchedulerService(
            repo,
            runner=runner,
            channel_registry=cast(Any, _Channels(channel)),
        )

        job = _job()  # defaults to session_mode="main"
        await repo.insert_job(job)

        captured: dict[str, Any] = {}
        original_run = cast(Any, runner.run)

        async def spy_run(**kwargs: Any) -> AgentRunResult:
            captured.update(kwargs)
            return await original_run(**kwargs)

        runner.run = cast(Any, spy_run)

        await service._fire_job(job)

        assert agent.calls == 1
        assert captured.get("session_id") == "telegram:private:c1"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_main_cron_uses_typed_active_session() -> None:
    engine, repo = await _repo()
    try:
        agent = _Agent()
        channel = _Channel()
        runner = SessionRunner(agent_loop=cast(Any, agent))

        class _Router:
            def __init__(self) -> None:
                self.address: ChatAddress | None = None

            def get_active_session_id(self, address: ChatAddress) -> str:
                self.address = address
                return "telegram:private:c1:active"

        router = _Router()
        service = SchedulerService(
            repo,
            runner=runner,
            channel_registry=cast(Any, _Channels(channel)),
            message_router=cast(Any, router),
        )

        job = replace(
            _job(),
            session_key="telegram:private:c1",
            chat_type="private",
        )
        await repo.insert_job(job)

        captured: dict[str, Any] = {}
        original_run = cast(Any, runner.run)

        async def spy_run(**kwargs: Any) -> AgentRunResult:
            captured.update(kwargs)
            return await original_run(**kwargs)

        runner.run = cast(Any, spy_run)

        await service._fire_job(job)

        assert agent.calls == 1
        assert captured.get("session_id") == "telegram:private:c1:active"
        assert router.address == ChatAddress(
            channel="telegram",
            target_type="private",
            target_id="c1",
        )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_list_jobs_returns_typed_and_legacy_jobs() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        await repo.insert_job(
            replace(
                _job(job_id="legacy"),
                session_key="telegram:c1",
                chat_type="",
            )
        )
        await repo.insert_job(
            replace(
                _job(job_id="typed"),
                session_key="telegram:private:c1",
                chat_type="private",
            )
        )

        jobs = await service.list_jobs(_address())

        assert [job.job_id for job in jobs] == ["typed", "legacy"]
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_isolated_session_roundtrip_from_repo() -> None:
    engine, repo = await _repo()
    try:
        job = _job()
        job = CronJob(
            job_id=job.job_id,
            platform=job.platform,
            chat_id=job.chat_id,
            session_key=job.session_key,
            prompt=job.prompt,
            mode=job.mode,
            fire_at=job.fire_at,
            interval_seconds=job.interval_seconds,
            cron_expression=job.cron_expression,
            max_runs=job.max_runs,
            run_count=job.run_count,
            is_active=job.is_active,
            created_at=job.created_at,
            next_fire_at=job.next_fire_at,
            last_fired_at=job.last_fired_at,
            workspace_id=job.workspace_id,
            session_mode="isolated",
        )
        await repo.insert_job(job)

        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.session_mode == "isolated"

        claimed = await repo.claim_due_jobs(
            (datetime.now(UTC) + timedelta(hours=1)).isoformat(), limit=1
        )
        assert len(claimed) == 1
        assert claimed[0].session_mode == "isolated"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_fresh_session_roundtrip_from_repo() -> None:
    engine, repo = await _repo()
    try:
        job = replace(_job(), session_mode="fresh")
        await repo.insert_job(job)

        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.session_mode == "fresh"

        claimed = await repo.claim_due_jobs(
            (datetime.now(UTC) + timedelta(hours=1)).isoformat(), limit=1
        )
        assert len(claimed) == 1
        assert claimed[0].session_mode == "fresh"
    finally:
        await engine.close()


# ── Named session mode tests ────────────────────────────────────


@pytest.mark.asyncio
async def test_create_job_named_session_mode() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        fire_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        job = await service.create_job(
            address=_address(),
            prompt="test",
            mode="once",
            fire_at=fire_at,
            session_mode="named",
            session_name="news-monitor",
        )
        assert job.session_mode == "named"
        assert job.session_name == "news-monitor"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_named_cron_uses_named_session_id() -> None:
    engine, repo = await _repo()
    try:
        agent = _Agent()
        channel = _Channel()
        runner = SessionRunner(agent_loop=cast(Any, agent))
        service = SchedulerService(
            repo,
            runner=runner,
            channel_registry=cast(Any, _Channels(channel)),
        )

        job = _job()
        job = CronJob(
            job_id=job.job_id,
            platform=job.platform,
            chat_id=job.chat_id,
            session_key=job.session_key,
            prompt=job.prompt,
            mode=job.mode,
            fire_at=job.fire_at,
            interval_seconds=job.interval_seconds,
            cron_expression=job.cron_expression,
            max_runs=job.max_runs,
            run_count=job.run_count,
            is_active=job.is_active,
            created_at=job.created_at,
            next_fire_at=job.next_fire_at,
            last_fired_at=job.last_fired_at,
            workspace_id=job.workspace_id,
            session_mode="named",
            session_name="news-monitor",
        )
        await repo.insert_job(job)

        captured: dict[str, Any] = {}
        original_run = cast(Any, runner.run)

        async def spy_run(**kwargs: Any) -> AgentRunResult:
            captured.update(kwargs)
            return await original_run(**kwargs)

        runner.run = cast(Any, spy_run)

        await service._fire_job(job)

        assert agent.calls == 1
        assert captured.get("session_id") == "telegram:private:c1:cron:news-monitor"
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_named_session_without_name_raises() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        fire_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        with pytest.raises(ValueError, match="session_name is required"):
            await service.create_job(
                address=_address(),
                prompt="test",
                mode="once",
                fire_at=fire_at,
                session_mode="named",
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_named_session_invalid_name_raises() -> None:
    engine, repo = await _repo()
    try:
        service = _make_service(engine, repo)
        fire_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        with pytest.raises(ValueError, match="must contain only letters"):
            await service.create_job(
                address=_address(),
                prompt="test",
                mode="once",
                fire_at=fire_at,
                session_mode="named",
                session_name="bad name!",
            )
    finally:
        await engine.close()


@pytest.mark.asyncio
async def test_named_session_roundtrip_from_repo() -> None:
    engine, repo = await _repo()
    try:
        job = _job()
        job = CronJob(
            job_id=job.job_id,
            platform=job.platform,
            chat_id=job.chat_id,
            session_key=job.session_key,
            prompt=job.prompt,
            mode=job.mode,
            fire_at=job.fire_at,
            interval_seconds=job.interval_seconds,
            cron_expression=job.cron_expression,
            max_runs=job.max_runs,
            run_count=job.run_count,
            is_active=job.is_active,
            created_at=job.created_at,
            next_fire_at=job.next_fire_at,
            last_fired_at=job.last_fired_at,
            workspace_id=job.workspace_id,
            session_mode="named",
            session_name="daily-digest",
        )
        await repo.insert_job(job)

        stored = await repo.get_job(job.job_id)
        assert stored is not None
        assert stored.session_mode == "named"
        assert stored.session_name == "daily-digest"

        claimed = await repo.claim_due_jobs(
            (datetime.now(UTC) + timedelta(hours=1)).isoformat(), limit=1
        )
        assert len(claimed) == 1
        assert claimed[0].session_mode == "named"
        assert claimed[0].session_name == "daily-digest"
    finally:
        await engine.close()
