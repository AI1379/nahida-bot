"""M4 Cron occurrence identity and lost-receipt replay protection.

The scheduler's optional coordination path records one effect per planned
occurrence (script + its optional Agent fallback, or a pure Agent fire).  These
tests use a real temporary SQLite database for both the Cron repository and the
coordination store, with fixed script/Agent/channel doubles and no real channels,
configuration or server access.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from nahida_bot.core.exec_runner import ExecResult, ExecRunner
from nahida_bot.core.exec_state import ExecProof
from nahida_bot.core.session_runner import SessionRunner
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.coordination import CoordinationStore
from nahida_bot.scheduler.models import CronJob, SchedulerConfig
from nahida_bot.scheduler.repository import CronRepository
from nahida_bot.scheduler.service import (
    SchedulerService,
    cron_occurrence_fingerprint,
    cron_occurrence_id,
)
from tests.test_scheduler import _Agent, _Channel, _Channels, _job

_SCRIPT_KIND = "cron_script"
_AGENT_KIND = "cron_agent"
_SECRET_COMMAND = "python /synthetic/secret-command.py --token=TOPSECRET"
_SECRET_PROMPT = "synthetic secret prompt that must never be logged"


def _script_job(**overrides: Any) -> CronJob:
    base = _job()
    return replace(
        base,
        prompt=_SECRET_PROMPT,
        executor_type="script_then_agent",
        script_command=_SECRET_COMMAND,
        script_working_dir="/synthetic/workdir",
        script_timeout_seconds=30,
        **overrides,
    )


def _agent_job(**overrides: Any) -> CronJob:
    return replace(_job(), **overrides)


def _effect_binding(job: CronJob, kind: str) -> tuple[str, str, str]:
    return (
        f"cron:{job.job_id}",
        cron_occurrence_id(job),
        cron_occurrence_fingerprint(job, kind=kind),
    )


class _RecordingStore:
    """Delegates to the real store while recording calls and injecting faults."""

    def __init__(
        self,
        inner: CoordinationStore,
        *,
        fail_begin: bool = False,
        fail_confirm: bool = False,
        confirm_commits_then_loses_ack: bool = False,
        abort_result: bool | None = None,
    ) -> None:
        self.inner = inner
        self.fail_begin = fail_begin
        self.fail_confirm = fail_confirm
        self.confirm_commits_then_loses_ack = confirm_commits_then_loses_ack
        self.abort_result = abort_result
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.begin_records: list[Any] = []

    async def get_effect(self, **kwargs: Any) -> Any:
        return await self.inner.get_effect(**kwargs)

    def named(self, name: str) -> list[dict[str, Any]]:
        return [kwargs for call, kwargs in self.calls if call == name]

    async def begin_effect(self, **kwargs: Any) -> Any:
        self.calls.append(("begin", dict(kwargs)))
        if self.fail_begin:
            raise RuntimeError("synthetic begin failure")
        record = await self.inner.begin_effect(**kwargs)
        self.begin_records.append(record)
        return record

    async def confirm_effect(self, **kwargs: Any) -> None:
        self.calls.append(("confirm", dict(kwargs)))
        if self.confirm_commits_then_loses_ack:
            await self.inner.confirm_effect(**kwargs)
            raise RuntimeError("synthetic lost confirm acknowledgement")
        if self.fail_confirm:
            raise RuntimeError("synthetic confirm failure")
        await self.inner.confirm_effect(**kwargs)

    async def unknown_effect(self, **kwargs: Any) -> None:
        self.calls.append(("unknown", dict(kwargs)))
        await self.inner.unknown_effect(**kwargs)

    async def abort_unstarted(self, **kwargs: Any) -> bool:
        self.calls.append(("abort", dict(kwargs)))
        if self.abort_result is not None:
            return self.abort_result
        return await self.inner.abort_unstarted(**kwargs)


class _ScriptRunner:
    """Fixed executable double returning scripted ExecResults in order."""

    def __init__(
        self,
        *results: ExecResult,
        wait_forever: bool = False,
        cancel_result: ExecResult | None = None,
        cancel_proof: ExecProof | None = None,
    ) -> None:
        self._results = list(results) or [
            ExecResult(0, started=True, cleanup_succeeded=True)
        ]
        self.wait_forever = wait_forever
        self.cancel_result = cancel_result
        self.cancel_proof = cancel_proof
        self.calls = 0
        self.entered: asyncio.Event | None = asyncio.Event() if wait_forever else None

    async def run(
        self,
        command: str,
        *,
        timeout: float | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        owner: str | None = None,
        service_class: str | None = None,
        attempt: Any = None,
        **_: Any,
    ) -> ExecResult:
        self.calls += 1
        if attempt is not None:
            attempt.begin()
        if self.entered is not None:
            self.entered.set()
        if self.wait_forever:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if attempt is not None and self.cancel_result is not None:
                    attempt.finish(self.cancel_result, proof=self.cancel_proof)
                raise
        result = self._results[min(self.calls - 1, len(self._results) - 1)]
        if attempt is not None:
            attempt.finish(result)
        return result


class _LostReceiptRunner:
    """Records dispatch evidence and then loses the script reply."""

    def __init__(self) -> None:
        self.calls = 0

    async def run(self, command: str, *, attempt: Any = None, **_: Any) -> ExecResult:
        self.calls += 1
        if attempt is not None:
            attempt.begin()
            attempt.dispatch()
        raise RuntimeError("synthetic transport lost after dispatch")


class _AbortRaceStore(_RecordingStore):
    """Another owner releases our attempt and creates a new one before we observe."""

    def __init__(self, inner: CoordinationStore) -> None:
        super().__init__(inner)
        self.race_attempt_id: str | None = None

    async def abort_unstarted(self, **kwargs: Any) -> bool:
        self.calls.append(("abort", dict(kwargs)))
        stale_attempt = kwargs["attempt_id"]
        assert await self.inner.abort_unstarted(**kwargs)
        rebound = await self.inner.begin_effect(
            scope=kwargs["scope"],
            operation_id=kwargs["operation_id"],
            kind=_SCRIPT_KIND,
            fingerprint=kwargs["fingerprint"],
        )
        assert rebound.fresh and rebound.attempt_id
        assert rebound.attempt_id != stale_attempt
        self.race_attempt_id = rebound.attempt_id
        return False


@pytest.fixture
async def env(tmp_path: Any):
    engine = DatabaseEngine(tmp_path / "cron-m4-occurrence.sqlite3")
    await engine.initialize()
    try:
        yield engine, CronRepository(engine), CoordinationStore(engine)
    finally:
        await engine.close()


def _service(
    repo: CronRepository,
    *,
    store: Any = None,
    script_runner: Any = None,
    agent: Any = None,
    channel: Any = None,
    config: SchedulerConfig | None = None,
) -> SchedulerService:
    runner = SessionRunner(agent_loop=cast(Any, agent)) if agent is not None else None
    return SchedulerService(
        repo,
        runner=runner,
        channel_registry=cast(Any, _Channels(channel)) if channel is not None else None,
        exec_runner=cast(Any, script_runner),
        config=config,
        coordination_store=cast(Any, store),
    )


async def _claim(repo: CronRepository) -> list[CronJob]:
    return await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)


async def _seed_effect(
    store: CoordinationStore,
    job: CronJob,
    *,
    kind: str = _SCRIPT_KIND,
    state: str = "dispatching",
    receipt: str | None = None,
) -> Any:
    scope, operation_id, fingerprint = _effect_binding(job, kind)
    record = await store.begin_effect(
        scope=scope,
        operation_id=operation_id,
        kind=kind,
        fingerprint=fingerprint,
    )
    assert record.fresh and record.attempt_id
    if state == "unknown":
        await store.unknown_effect(
            scope=scope,
            operation_id=operation_id,
            fingerprint=fingerprint,
            attempt_id=record.attempt_id,
        )
    elif state == "confirmed":
        await store.confirm_effect(
            scope=scope,
            operation_id=operation_id,
            fingerprint=fingerprint,
            receipt=receipt or "script_ok",
            attempt_id=record.attempt_id,
        )
    return record


async def _effect_state(
    store: CoordinationStore, job: CronJob, *, kind: str = _SCRIPT_KIND
) -> tuple[str | None, str | None]:
    scope, operation_id, fingerprint = _effect_binding(job, kind)
    record = await store.get_effect(
        scope=scope, operation_id=operation_id, fingerprint=fingerprint
    )
    return (record.state, record.receipt) if record is not None else (None, None)


# ── Stable identity ───────────────────────────────────────────────────────


def test_occurrence_key_is_stable_and_excludes_claim_time_and_script_text() -> None:
    job = _script_job()
    claimed_later = replace(job, claimed_at="2099-01-01T00:00:00+00:00")
    edited = replace(
        job,
        prompt="a different prompt",
        script_command="python /synthetic/other.py --token=OTHER",
        script_working_dir="/elsewhere",
        executor_type="script_then_agent",
    )

    assert cron_occurrence_id(claimed_later) == cron_occurrence_id(job)
    # Editing dispatch parameters at the same due time stays the same
    # occurrence key, but changes the fingerprint, so it cannot be dispatched
    # as if it were a brand-new occurrence.
    assert cron_occurrence_id(edited) == cron_occurrence_id(job)
    assert cron_occurrence_fingerprint(
        edited, kind=_SCRIPT_KIND
    ) != cron_occurrence_fingerprint(job, kind=_SCRIPT_KIND)
    assert cron_occurrence_fingerprint(
        job, kind=_AGENT_KIND
    ) != cron_occurrence_fingerprint(job, kind=_SCRIPT_KIND)

    later_due = replace(job, next_fire_at="2099-01-01T00:00:00+00:00")
    other_plan = replace(job, cron_expression="*/5 * * * *")
    assert cron_occurrence_id(later_due) != cron_occurrence_id(job)
    assert cron_occurrence_id(other_plan) != cron_occurrence_id(job)
    assert cron_occurrence_id(replace(job, created_at="yesterday")) != (
        cron_occurrence_id(job)
    )


# ── Normal script and script → Agent fallback ─────────────────────────────


async def test_normal_script_confirms_occurrence_without_agent(env) -> None:
    _engine, repo, store = env
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(ExecResult(0, started=True, cleanup_succeeded=True))
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 1 and stored.failure_count == 0
    assert stored.last_error is None
    assert await _effect_state(store, job) == ("confirmed", "script_ok")


async def test_clean_script_failure_runs_agent_fallback_once_under_same_occurrence(
    env,
) -> None:
    _engine, repo, store = env
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(
        ExecResult(
            2, termination_reason="exit_error", started=True, cleanup_succeeded=True
        )
    )
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 1
    assert channel.sent[0][1].text == "done"
    stored = await repo.get_job(job.job_id)
    assert stored is not None and stored.run_count == 1 and stored.is_active is False
    assert await _effect_state(store, job) == ("confirmed", "fallback_ok")


# ── Confirmed / unconfirmed reclaims ──────────────────────────────────────


@pytest.mark.parametrize("script", [False, True])
@pytest.mark.parametrize("state", ["confirmed", "unknown", "dispatching"])
async def test_recovery_evidence_precedes_lateness(env, script, state):
    _, repo, store = env
    overdue = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    job = (_script_job if script else _agent_job)(next_fire_at=overdue)
    kind = _SCRIPT_KIND if script else _AGENT_KIND
    receipt = "script_ok" if script else "agent_ok"
    await _seed_effect(store, job, kind=kind, state=state, receipt=receipt)
    await repo.insert_job(job)
    agent, runner = _Agent(), _ScriptRunner()
    service = _service(
        repo,
        store=store,
        agent=agent,
        script_runner=runner,
        channel=_Channel(),
        config=SchedulerConfig(max_fire_lateness_seconds=60),
    )
    (claimed,) = await _claim(repo)
    await service._fire_job(claimed)
    saved = await repo.get_job(job.job_id)
    assert saved and not saved.is_active and saved.claimed_at is None
    assert agent.calls == runner.calls == saved.failure_count == 0
    if state == "confirmed":
        assert saved.run_count == 1 and not saved.last_error
    else:
        assert saved.last_error == f"occurrence_effect_{state}"
        assert saved.run_count == 0 and saved.next_fire_at == overdue


@pytest.mark.parametrize("receipt", ["script_ok", "fallback_ok"])
async def test_confirmed_occurrence_reclaim_completes_without_any_execution(
    env, receipt: str
) -> None:
    _engine, repo, store = env
    job = _script_job()
    await _seed_effect(store, job, state="confirmed", receipt=receipt)
    await repo.insert_job(job)
    script = _ScriptRunner()
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 0
    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 1 and stored.failure_count == 0
    assert await _effect_state(store, job) == ("confirmed", receipt)


@pytest.mark.parametrize("state", ["dispatching", "unknown"])
async def test_unconfirmed_occurrence_reclaim_blocks_without_replay_or_fallback(
    env, state: str
) -> None:
    _engine, repo, store = env
    job = _script_job()
    await _seed_effect(store, job, state=state)
    await repo.insert_job(job)
    script = _ScriptRunner()
    agent = _Agent()
    channel = _Channel()
    events: list[tuple[str, str, dict[str, Any]]] = []

    async def on_event(event_type: str, job_id: str, **kwargs: Any) -> None:
        events.append((event_type, job_id, kwargs))

    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    service.on_job_event = on_event
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 0
    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.next_fire_at == job.next_fire_at
    assert stored.last_error == f"occurrence_effect_{state}"
    assert await _claim(repo) == []
    assert await _effect_state(store, job) == (state, None)
    assert events and events[0][0] == "blocked"


async def test_edited_script_at_same_due_time_is_rejected_as_conflict(env) -> None:
    _engine, repo, store = env
    original = _script_job()
    await _seed_effect(store, original, state="dispatching")
    edited = replace(
        original, script_command="python /synthetic/edited.py --token=NEW", prompt="new"
    )
    assert cron_occurrence_id(edited) == cron_occurrence_id(original)
    await repo.insert_job(edited)
    script = _ScriptRunner()
    agent = _Agent()
    service = _service(repo, store=store, script_runner=script, agent=agent)
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 0
    assert agent.calls == 0
    stored = await repo.get_job(edited.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.last_error == "occurrence_effect_conflict"
    assert (await _effect_state(store, original))[0] == "dispatching"


# ── Resource refusal and retry of the same occurrence ─────────────────────


@pytest.mark.parametrize(
    "reason",
    [
        "busy",
        "queue_full",
        "queue_timeout",
        "execution_unavailable",
        "host_memory_pressure",
    ],
)
async def test_resource_defer_releases_effect_and_reclaims_same_occurrence(
    env, reason: str
) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(
        ExecResult(termination_reason=reason, started=False),
        ExecResult(0, started=True, cleanup_succeeded=True),
    )
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )

    (first,) = await _claim(repo)
    await service._fire_job(first)

    # Not started: the claim is released, no failure/run is counted and the
    # original due time is preserved for the same occurrence.
    assert script.calls == 1
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is True
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.next_fire_at == job.next_fire_at
    assert stored.fire_at == job.fire_at
    assert job.job_id in service._admission_retries
    assert await _effect_state(inner, job) == (None, None)  # released → unstarted
    assert len(store.named("abort")) == 1
    first_attempt = store.begin_records[0].attempt_id
    assert first_attempt
    assert store.named("abort")[0]["attempt_id"] == first_attempt
    assert store.named("confirm") == []
    assert store.named("unknown") == []

    # A later poll reclaims the same plan occurrence.
    (second,) = await _claim(repo)
    assert second.next_fire_at == first.next_fire_at
    await service._fire_job(second)

    assert script.calls == 2
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None and stored.run_count == 1 and stored.is_active is False
    begins = store.named("begin")
    assert len(begins) == 2
    assert begins[0]["operation_id"] == begins[1]["operation_id"]
    assert begins[0]["fingerprint"] == begins[1]["fingerprint"]
    assert begins[0]["scope"] == "cron:job1"
    assert begins[0]["kind"] == _SCRIPT_KIND
    assert len(store.named("abort")) == 1
    assert len(store.named("confirm")) == 1
    assert store.named("confirm")[0]["receipt"] == "script_ok"
    second_attempt = store.begin_records[1].attempt_id
    assert second_attempt and second_attempt != first_attempt
    assert store.named("confirm")[0]["attempt_id"] == second_attempt
    assert await _effect_state(inner, job) == ("confirmed", "script_ok")


async def test_abort_rejection_blocks_defer_instead_of_releasing_claim(env) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner, abort_result=False)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(ExecResult(termination_reason="queue_full", started=False))
    agent = _Agent()
    service = _service(repo, store=store, script_runner=script, agent=agent)
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.next_fire_at == job.next_fire_at
    assert stored.last_error == "occurrence_release_unconfirmed"
    assert job.job_id not in service._admission_retries
    assert len(store.named("abort")) == 1
    assert await _effect_state(inner, job) == ("dispatching", None)
    assert await _claim(repo) == []


async def test_abort_race_cannot_release_a_new_attempt_and_blocks_job(env) -> None:
    _engine, repo, inner = env
    store = _AbortRaceStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(ExecResult(termination_reason="queue_full", started=False))
    agent = _Agent()
    service = _service(repo, store=store, script_runner=script, agent=agent)
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.last_error == "occurrence_release_unconfirmed"
    assert job.job_id not in service._admission_retries
    scope, operation_id, fingerprint = _effect_binding(job, _SCRIPT_KIND)
    stale_attempt = store.begin_records[0].attempt_id
    assert stale_attempt and store.race_attempt_id
    assert store.named("abort")[0]["attempt_id"] == stale_attempt
    # The stale caller can never clear the newly claimed attempt (ABA guard).
    assert not await inner.abort_unstarted(
        scope=scope,
        operation_id=operation_id,
        fingerprint=fingerprint,
        attempt_id=stale_attempt,
    )
    assert await _effect_state(inner, job) == ("dispatching", None)
    # Only the current attempt can release its own record.
    assert await inner.abort_unstarted(
        scope=scope,
        operation_id=operation_id,
        fingerprint=fingerprint,
        attempt_id=store.race_attempt_id,
    )
    assert await _effect_state(inner, job) == (None, None)


async def test_c1_quarantined_slot_defers_then_reclaims_same_occurrence(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    runner = ExecRunner(max_concurrency=1, min_available_memory_mb=0)
    pool = runner.admission
    async with pool.slot("previous", "interactive", 1) as lease:
        pool.quarantine(lease)
    start = AsyncMock(return_value=ExecResult(0, started=True, cleanup_succeeded=True))
    monkeypatch.setattr(runner, "_run", start)
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=runner, agent=agent, channel=channel
    )

    (first,) = await _claim(repo)
    await service._fire_job(first)

    start.assert_not_awaited()
    assert agent.calls == 0
    assert await _effect_state(inner, job) == (None, None)
    stored = await repo.get_job(job.job_id)
    assert stored is not None and stored.is_active is True and stored.claimed_at is None
    assert stored.run_count == 0 and stored.failure_count == 0
    assert pool.snapshot["quarantined"] == 1
    assert len(store.named("abort")) == 1

    pool.release_quarantine(lease)
    (second,) = await _claim(repo)
    assert second.next_fire_at == first.next_fire_at
    await service._fire_job(second)

    start.assert_awaited_once()
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None and stored.run_count == 1 and stored.is_active is False
    begins = store.named("begin")
    assert len(begins) == 2
    assert begins[0]["operation_id"] == begins[1]["operation_id"]
    assert await _effect_state(inner, job) == ("confirmed", "script_ok")


# ── Failure/cancel/timeout classification and effect safety ───────────────


async def test_begin_failure_blocks_without_dispatch(env) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner, fail_begin=True)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner()
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 0
    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.next_fire_at == job.next_fire_at
    assert stored.last_error == "occurrence_effect_unavailable"
    assert await _effect_state(inner, job) == (None, None)


async def test_confirmation_ack_lost_blocks_for_review_and_never_reruns(
    env,
) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner, confirm_commits_then_loses_ack=True)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner()
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.last_error == "script_result_uncertain"
    # The committed confirmation is kept; review must not invent a rerun.
    assert await _effect_state(inner, job) == ("confirmed", "script_ok")

    # Explicitly reactivating the same due time and reclaiming the occurrence
    # still must not execute anything: the confirmation finalizes it instead.
    assert await repo.activate_job(job.job_id, next_fire_at=job.next_fire_at)
    (reclaimed,) = await _claim(repo)
    assert reclaimed.next_fire_at == job.next_fire_at
    await service._fire_job(reclaimed)
    assert script.calls == 1
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None and stored.run_count == 1 and stored.is_active is False


async def test_confirmation_failure_without_commit_freezes_unknown_and_blocks(
    env,
) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner, fail_confirm=True)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner()
    agent = _Agent()
    service = _service(repo, store=store, script_runner=script, agent=agent)
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.last_error == "script_result_uncertain"
    assert await _effect_state(inner, job) == ("unknown", None)
    assert await _claim(repo) == []


async def test_cancelled_before_start_releases_claim_and_reclaims_same_occurrence(
    env,
) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(
        wait_forever=True,
        cancel_result=ExecResult(
            termination_reason="parent_disconnected",
            started=False,
            cleanup_succeeded=True,
        ),
        cancel_proof=ExecProof.NOT_STARTED,
    )
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    (claimed,) = await _claim(repo)

    task = asyncio.create_task(service._fire_job(claimed))
    assert script.entered is not None
    await script.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert script.calls == 1
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is True
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.next_fire_at == job.next_fire_at
    assert await _effect_state(inner, job) == (None, None)  # aborted, not started
    assert len(store.named("abort")) == 1
    assert store.named("unknown") == []

    # Next poll re-claims the same occurrence and may run it once.
    success = _ScriptRunner()
    service._exec_runner = cast(Any, success)
    (again,) = await _claim(repo)
    assert again.next_fire_at == job.next_fire_at
    await service._fire_job(again)

    assert success.calls == 1
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None and stored.run_count == 1 and stored.is_active is False
    begins = store.named("begin")
    assert len(begins) == 2
    assert begins[0]["operation_id"] == begins[1]["operation_id"]
    assert await _effect_state(inner, job) == ("confirmed", "script_ok")


async def test_cancelled_after_start_blocks_and_marks_effect_unknown(env) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(
        wait_forever=True,
        cancel_result=ExecResult(
            termination_reason="parent_disconnected",
            started=True,
            cleanup_succeeded=True,
        ),
        cancel_proof=ExecProof.STARTED,
    )
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    (claimed,) = await _claim(repo)

    task = asyncio.create_task(service._fire_job(claimed))
    assert script.entered is not None
    await script.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert script.calls == 1
    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.last_error == "script_interrupted"
    assert await _effect_state(inner, job) == ("unknown", None)
    assert len(store.named("unknown")) == 1
    assert store.named("unknown")[0]["attempt_id"] == store.begin_records[0].attempt_id
    assert (
        store.named("unknown")[0]["fingerprint"]
        == _effect_binding(job, _SCRIPT_KIND)[2]
    )
    assert store.named("abort") == []
    assert await _claim(repo) == []


async def test_job_deadline_after_script_start_blocks_without_fallback(env) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(
        wait_forever=True,
        cancel_result=ExecResult(
            termination_reason="parent_disconnected",
            started=True,
            cleanup_succeeded=True,
        ),
        cancel_proof=ExecProof.STARTED,
    )
    agent = _Agent()
    service = _service(
        repo,
        store=store,
        script_runner=script,
        agent=agent,
        config=SchedulerConfig(job_timeout_seconds=0.05),
    )
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.last_error == "script_deadline"
    assert await _effect_state(inner, job) == ("unknown", None)
    assert len(store.named("unknown")) == 1
    assert await _claim(repo) == []


async def test_job_deadline_before_script_start_keeps_failure_retry_semantics(
    env,
) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(
        wait_forever=True,
        cancel_result=ExecResult(
            termination_reason="parent_disconnected",
            started=False,
            cleanup_succeeded=True,
        ),
        cancel_proof=ExecProof.NOT_STARTED,
    )
    agent = _Agent()
    service = _service(
        repo,
        store=store,
        script_runner=script,
        agent=agent,
        config=SchedulerConfig(job_timeout_seconds=0.05, failure_retry_seconds=123),
    )
    (claimed,) = await _claim(repo)

    before = datetime.now(UTC)
    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 0
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is True
    assert stored.run_count == 0 and stored.failure_count == 1
    assert stored.last_error == "timeout"
    retry_at = datetime.fromisoformat(stored.next_fire_at)
    assert (
        before + timedelta(seconds=120) <= retry_at <= before + timedelta(seconds=125)
    )
    # The proven non-start was aborted; a future retry is a new occurrence key.
    assert await _effect_state(inner, job) == (None, None)
    assert len(store.named("abort")) == 1
    assert stored.next_fire_at != job.next_fire_at


async def test_rejected_script_blocks_without_agent_fallback(env) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(
        ExecResult(
            termination_reason="spawn_error",
            started=False,
            cleanup_succeeded=True,
        )
    )
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert "script_rejected" in (stored.last_error or "")
    assert await _effect_state(inner, job) == (None, None)
    assert len(store.named("abort")) == 1


async def test_lost_script_receipt_blocks_without_agent_fallback_or_replay(
    env,
) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    script = _LostReceiptRunner()
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo, store=store, script_runner=script, agent=agent, channel=channel
    )
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert script.calls == 1
    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.next_fire_at == job.next_fire_at
    assert (stored.last_error or "").startswith("script_indeterminate:")
    assert await _effect_state(inner, job) == ("unknown", None)
    assert len(store.named("unknown")) == 1
    assert store.named("unknown")[0]["attempt_id"] == store.begin_records[0].attempt_id
    assert store.named("confirm") == []
    assert await _claim(repo) == []


async def test_startup_finalizes_confirmed_script_before_orphan_sweep(env):
    _, repo, store = env
    job = _script_job()
    await repo.insert_job(job)
    (claimed,) = await _claim(repo)
    await _seed_effect(store, claimed, state="confirmed", receipt="script_ok")
    script = _ScriptRunner()
    service = _service(
        repo,
        store=store,
        script_runner=script,
        config=SchedulerConfig(memory_dreaming_enabled=False),
    )
    await service.start()
    await service.stop()
    saved = await repo.get_job(job.job_id)
    assert saved and not saved.is_active and not saved.last_error
    assert saved.run_count == 1 and saved.claimed_at is None and not script.calls


async def test_startup_keeps_orphaned_script_claim_paused_with_coordination(
    env,
) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    (claimed,) = await _claim(repo)
    assert claimed.claimed_at is not None
    script = _ScriptRunner()
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo,
        store=store,
        script_runner=script,
        agent=agent,
        channel=channel,
        config=SchedulerConfig(poll_interval_seconds=10, memory_dreaming_enabled=False),
    )

    await service.start()
    await service.stop()

    # The existing CronRepository recovery pauses orphaned script claims; the
    # coordination path neither dispatches nor creates a fresh effect for it.
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.last_error == "script_recovery_required"
    assert stored.run_count == 0 and stored.failure_count == 0
    assert script.calls == 0
    assert agent.calls == 0
    assert channel.sent == []
    assert store.calls == []
    assert await _effect_state(inner, job) == (None, None)
    assert await _claim(repo) == []


# ── Pure Agent Cron uses the same occurrence guard ────────────────────────


async def test_pure_agent_occurrence_confirms_and_blocks_unknown_reclaim(env) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _agent_job()
    await repo.insert_job(job)
    agent = _Agent()
    channel = _Channel()
    service = _service(repo, store=store, agent=agent, channel=channel)
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert agent.calls == 1
    assert channel.sent[0][1].text == "done"
    stored = await repo.get_job(job.job_id)
    assert stored is not None and stored.run_count == 1 and stored.is_active is False
    assert await _effect_state(inner, job, kind=_AGENT_KIND) == (
        "confirmed",
        "agent_ok",
    )
    assert store.named("begin")[0]["kind"] == _AGENT_KIND
    assert store.named("begin")[0]["scope"] == "cron:job1"


@pytest.mark.parametrize("state", ["dispatching", "unknown"])
async def test_pure_agent_reclaim_with_unconfirmed_effect_blocks_without_rerun(
    env, state: str
) -> None:
    _engine, repo, store = env
    job = _agent_job()
    await _seed_effect(store, job, kind=_AGENT_KIND, state=state)
    await repo.insert_job(job)
    agent = _Agent()
    channel = _Channel()
    service = _service(repo, store=store, agent=agent, channel=channel)
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.last_error == f"occurrence_effect_{state}"


@pytest.mark.parametrize("report", ["absent", "empty", "cancelled", "incomplete"])
async def test_unverified_agent_cannot_confirm_or_deliver(env, report):
    from nahida_bot.agent.loop import LoopEvent

    class Unverified(_Agent):
        async def run_stream(self, **kwargs):
            self.calls += 1
            if report != "absent":
                yield LoopEvent(
                    type="done",
                    final_response="unverified",
                    terminal_state="" if report == "empty" else report,
                )

    _, repo, store = env
    job = _agent_job()
    await repo.insert_job(job)
    agent, channel = Unverified(), _Channel()
    service = _service(repo, store=store, agent=agent, channel=channel)
    (claimed,) = await _claim(repo)
    await service._fire_job(claimed)
    saved = await repo.get_job(job.job_id)
    assert (
        saved
        and not saved.is_active
        and not saved.run_count
        and not saved.failure_count
    )
    assert saved.last_error == "occurrence_effect_unconfirmed"
    assert agent.calls == 1 and not channel.sent
    assert await _effect_state(store, job, kind=_AGENT_KIND) == ("unknown", None)


async def test_pure_agent_unknown_effect_is_reviewed_not_retried(env) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _agent_job()
    await repo.insert_job(job)
    agent = _Agent(fail=True)
    channel = _Channel()
    service = _service(repo, store=store, agent=agent, channel=channel)
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert agent.calls == 1
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.claimed_at is None and stored.is_active is False
    assert stored.run_count == 0 and stored.failure_count == 0
    assert stored.last_error == "occurrence_effect_unconfirmed"
    assert await _effect_state(inner, job, kind=_AGENT_KIND) == ("unknown", None)
    assert await _claim(repo) == []


async def test_pure_agent_confirmed_reclaim_completes_without_rerun(env) -> None:
    _engine, repo, store = env
    job = _agent_job()
    await _seed_effect(
        store, job, kind=_AGENT_KIND, state="confirmed", receipt="agent_ok"
    )
    await repo.insert_job(job)
    agent = _Agent()
    channel = _Channel()
    service = _service(repo, store=store, agent=agent, channel=channel)
    (claimed,) = await _claim(repo)

    await service._fire_job(claimed)

    assert agent.calls == 0
    assert channel.sent == []
    stored = await repo.get_job(job.job_id)
    assert stored is not None and stored.run_count == 1 and stored.is_active is False


@pytest.mark.parametrize("recovered", [False, True])
async def test_restart_reclaim_of_unconfirmed_agent_effect_blocks_without_rerun(
    env, recovered: bool
) -> None:
    _engine, repo, store = env
    job = _agent_job()
    await _seed_effect(store, job, kind=_AGENT_KIND, state="dispatching")
    await repo.insert_job(job)
    (claimed,) = await _claim(repo)
    assert claimed.claimed_at is not None
    if recovered:
        # An entrypoint may fence pending dispatches before admitting work.
        assert await store.recover_pending() == 1
    # Restart recovery releases orphaned pure-Agent claims for re-claim.
    assert await repo.release_stale_claims() == 1
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo,
        store=store,
        agent=agent,
        channel=channel,
        config=SchedulerConfig(
            poll_interval_seconds=0.01, memory_dreaming_enabled=False
        ),
    )

    await service.start()
    try:
        deadline = asyncio.get_running_loop().time() + 3
        stored = None
        while asyncio.get_running_loop().time() < deadline:
            stored = await repo.get_job(job.job_id)
            if (
                stored is not None
                and not stored.is_active
                and stored.claimed_at is None
            ):
                break
            await asyncio.sleep(0.01)
    finally:
        await service.stop()

    assert stored is not None and stored.is_active is False
    assert stored.claimed_at is None
    assert stored.run_count == 0 and stored.failure_count == 0
    expected_state = "unknown" if recovered else "dispatching"
    assert stored.last_error == f"occurrence_effect_{expected_state}"
    assert agent.calls == 0
    assert channel.sent == []
    assert await _effect_state(store, job, kind=_AGENT_KIND) == (expected_state, None)


async def test_restart_reclaim_of_confirmed_agent_effect_completes_without_rerun(
    env,
) -> None:
    _engine, repo, store = env
    job = _agent_job()
    await _seed_effect(
        store, job, kind=_AGENT_KIND, state="confirmed", receipt="agent_ok"
    )
    await repo.insert_job(job)
    (claimed,) = await _claim(repo)
    assert claimed.claimed_at is not None
    assert await repo.release_stale_claims() == 1
    agent = _Agent()
    channel = _Channel()
    service = _service(
        repo,
        store=store,
        agent=agent,
        channel=channel,
        config=SchedulerConfig(
            poll_interval_seconds=0.01, memory_dreaming_enabled=False
        ),
    )

    await service.start()
    try:
        deadline = asyncio.get_running_loop().time() + 3
        stored = None
        while asyncio.get_running_loop().time() < deadline:
            stored = await repo.get_job(job.job_id)
            if (
                stored is not None
                and not stored.is_active
                and stored.claimed_at is None
                and stored.run_count == 1
            ):
                break
            await asyncio.sleep(0.01)
    finally:
        await service.stop()

    assert stored is not None and stored.is_active is False
    assert stored.claimed_at is None and stored.run_count == 1
    assert stored.failure_count == 0
    assert agent.calls == 0
    assert channel.sent == []
    assert await _effect_state(store, job, kind=_AGENT_KIND) == (
        "confirmed",
        "agent_ok",
    )


# ── Privacy ────────────────────────────────────────────────────────────────


async def test_occurrence_logs_and_errors_never_expose_script_or_prompt(env) -> None:
    _engine, repo, inner = env
    store = _RecordingStore(inner)
    job = _script_job()
    await repo.insert_job(job)
    script = _ScriptRunner(
        ExecResult(
            1,
            termination_reason="new_reason",
            started=True,
            cleanup_succeeded=True,
        )
    )
    agent = _Agent()
    service = _service(repo, store=store, script_runner=script, agent=agent)
    (claimed,) = await _claim(repo)

    with capture_logs() as logs:
        await service._fire_job(claimed)

    rendered = repr(logs)
    assert agent.calls == 0
    assert _SECRET_COMMAND not in rendered
    assert _SECRET_PROMPT not in rendered
    assert _SECRET_COMMAND.split("--token=")[-1] not in rendered
    stored = await repo.get_job(job.job_id)
    assert stored is not None
    assert stored.last_error is not None
    assert _SECRET_COMMAND not in stored.last_error
    assert _SECRET_PROMPT not in stored.last_error
    assert any(entry.get("event") == "scheduler.fire_blocked" for entry in logs)
    assert await _effect_state(inner, job) == ("unknown", None)
