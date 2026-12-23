"""Cross-layer tests for application-owned execution and durable fire settlement."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from nahida_bot.agent.context import ContextBuilder
from nahida_bot.agent.loop import (
    AgentLoop,
    AgentLoopConfig,
    ToolExecutionResult,
    ToolExecutor,
)
from nahida_bot.agent.providers import ProviderResponse, ToolCall, ToolDefinition
from nahida_bot.core.exec_runner import ExecRunner
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.scheduler.models import SchedulerConfig
from nahida_bot.scheduler.repository import CronRepository
from nahida_bot.scheduler.service import SchedulerService
from tests.test_agent_loop import _QueuedProvider
from tests.test_exec_runner import script
from tests.test_scheduler import _job
from tests.test_exec_supervisor_backend import (
    runner_setup as runner_setup,
    rust_supervisor as rust_supervisor,
)

pytestmark = pytest.mark.asyncio


async def claim(repo):
    return await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)


async def start_fire(repo, runner, tmp_path, cmd):
    job = replace(
        _job(),
        executor_type="script_then_agent",
        script_command=cmd,
        script_working_dir=str(tmp_path),
        script_timeout_seconds=10,
    )
    await repo.insert_job(job)
    (claimed,) = await claim(repo)
    service = SchedulerService(repo, exec_runner=runner)
    service._execute_agent_fire = AsyncMock()
    service._send_error = AsyncMock()
    return job, asyncio.create_task(service._fire_job(claimed))


@pytest.mark.parametrize("payload,exit_code", [("", 0), ("{", 0), ("{}", 0), ("", 1)])
@pytest.mark.parametrize("backend", ["python", "rust"])
async def test_cancel_after_dispatch_without_valid_reply(
    tmp_path, payload, exit_code, backend, monkeypatch
):
    if backend == "rust":
        pytest.importorskip("nahida_exec_native")
    marker = tmp_path / "effect"
    # Read a real request. Only the test marker is written. Return the
    # simulated invalid reply when the parent signals cancellation by EOF.
    stub = (
        "import pathlib,sys\nsys.stdin.readline()\n"
        f"pathlib.Path({str(marker)!r}).write_text('X')\n"
        "sys.stdin.read()\n"
        f"sys.stdout.write({payload!r})\nsys.exit({exit_code})\n"
    )
    monkeypatch.setattr(
        ExecRunner, "_supervisor_command", lambda self: [sys.executable, "-c", stub]
    )
    runner = ExecRunner(runner_backend=backend, min_available_memory_mb=0)
    assert runner._unavailable_error is None
    db = DatabaseEngine(tmp_path / "cron.db")
    await db.initialize()
    repo = CronRepository(db)
    task = None
    try:
        job, task = await start_fire(repo, runner, tmp_path, "fixture")
        async with asyncio.timeout(6):
            while not marker.exists() or not marker.stat().st_size:
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        saved = await repo.get_job(job.job_id)
        assert runner.admission.snapshot["quarantined"] == 1
        assert saved.failure_count == 0
        assert not await claim(repo), "Dispatched job became due after a lost reply"
        assert not saved.is_active and saved.last_error
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await db.close()


async def test_cancel_waiting_for_success_commit_then_restart(
    tmp_path,
    runner_setup,  # noqa: F811
):
    db = DatabaseEngine(tmp_path / "cron.db")
    await db.initialize()
    repo = CronRepository(db)
    entered = asyncio.Event()
    complete = repo.complete_fire

    async def observe(*args, **kwargs):
        entered.set()
        return await complete(*args, **kwargs)

    repo.complete_fire = observe
    cmd = script(tmp_path, "import pathlib\npathlib.Path('effect').write_text('X')\n")
    task = None
    try:
        # start_fire creates but does not yield to the new task before returning.
        job, task = await start_fire(
            repo, runner_setup[0](check_interval_seconds=1.0), tmp_path, cmd
        )
        async with db.write_lock:
            await asyncio.wait_for(entered.wait(), 8)
            assert (tmp_path / "effect").read_text() == "X"
            task.cancel()
            await asyncio.sleep(0)
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        await db.close()
        await db.initialize()
        # Mirror SchedulerService.start without starting the polling loop.
        await repo.release_stale_claims()
        assert not await claim(repo), "A successful one-shot was redelivered on restart"
        saved = await repo.get_job(job.job_id)
        assert not saved.is_active and saved.run_count == 1
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await db.close()


@pytest.mark.parametrize("use_stop_event", [True, False])
async def test_agent_exec_tool_budget_is_not_run_cancellation(
    tmp_path,
    runner_setup,  # noqa: F811
    use_stop_event,
):
    runner = runner_setup[0](check_interval_seconds=1.0)
    cmd = script(
        tmp_path, "import time,pathlib\npathlib.Path('running').touch()\ntime.sleep(5)"
    )

    class Executor(ToolExecutor):
        async def execute(self, call):
            result = await runner.run(cmd, timeout=5, cwd=str(tmp_path), env=None)
            return ToolExecutionResult.success(output=result.termination_reason)

    provider = _QueuedProvider(
        [
            ProviderResponse(content="", tool_calls=[ToolCall("1", "exec", {})]),
            ProviderResponse(content="done after timeout"),
        ]
    )
    agent = AgentLoop(
        provider=provider,
        context_builder=ContextBuilder(),
        tool_executor=Executor(),
        config=AgentLoopConfig(tool_timeout_seconds=0.8, tool_retry_attempts=0),
    )
    try:
        res = await agent.run(
            user_message="test",
            system_prompt="test",
            tools=[
                ToolDefinition(
                    name="exec",
                    description="fixture",
                    parameters={"type": "object", "properties": {}},
                )
            ],
            stop_event=asyncio.Event() if use_stop_event else None,
        )
    except asyncio.CancelledError as exc:
        pytest.fail(
            f"No external stop requested, but the run raised {type(exc).__name__}"
        )
    assert (tmp_path / "running").exists()
    assert json.loads(res.tool_messages[0].content)["error"]["code"] == "tool_timeout"
    assert res.final_response == "done after timeout"


async def test_restart_recovers_only_non_script_claims(tmp_path):
    db = DatabaseEngine(tmp_path / "recovery.db")
    await db.initialize()
    repo = CronRepository(db)
    try:
        script_job = replace(
            _job(), executor_type="script_then_agent", script_command="fixture"
        )
        await repo.insert_job(script_job)
        await repo.insert_job(_job(job_id="agent"))
        now = datetime.now(UTC).isoformat()
        claimed = await repo.claim_due_jobs(now, limit=2)
        assert len(claimed) == 2 and all(job.claimed_at == now for job in claimed)
        await db.close()
        await db.initialize()
        assert await repo.release_stale_claims() == 1
        assert await repo.release_stale_claims() == 0
        saved = await repo.get_job(script_job.job_id)
        assert not saved.is_active and saved.claimed_at is None
        assert saved.last_error == "script_recovery_required"
        assert saved.run_count == saved.failure_count == 0
        assert saved.next_fire_at == script_job.next_fire_at
        assert [job.job_id for job in await claim(repo)] == ["agent"]
    finally:
        await db.close()


async def test_delayed_ownership_cannot_replace_newer_claim(tmp_path):
    db = DatabaseEngine(tmp_path / "claims.db")
    await db.initialize()
    repo = CronRepository(db)
    try:
        await repo.insert_job(_job())
        (first,) = await claim(repo)
        assert await repo.release_claim(first)
        (second,) = await repo.claim_due_jobs("2100-01-01T00:00:00+00:00", limit=1)
        assert not await repo.release_claim(first)
        assert not await repo.block_fire(first, "old")
        assert not await repo.delete_job(first.job_id)
        assert not await repo.complete_fire(
            first, next_fire_at=None, fired_at=first.next_fire_at
        )
        assert await repo.complete_fire(
            second, next_fire_at=None, fired_at=second.next_fire_at
        )
        assert not await repo.complete_fire(
            second, next_fire_at=None, fired_at=second.next_fire_at
        )
        assert (await repo.get_job(first.job_id)).run_count == 1
    finally:
        await db.close()


@pytest.mark.parametrize(
    "failure", [TimeoutError, RuntimeError, asyncio.CancelledError]
)
async def test_fallback_cannot_retry_original_script(tmp_path, failure):
    from nahida_bot.core.exec_runner import ExecResult

    db = DatabaseEngine(tmp_path / "fallback.db")
    await db.initialize()
    repo = CronRepository(db)
    try:
        job = replace(
            _job(), executor_type="script_then_agent", script_command="fixture"
        )
        await repo.insert_job(job)
        (claimed,) = await claim(repo)
        runner = ExecRunner()
        runner.run = AsyncMock(
            return_value=ExecResult(
                7, termination_reason="exit_error", started=True, cleanup_succeeded=True
            )
        )
        service = SchedulerService(repo, exec_runner=runner)
        service._execute_agent_fire = AsyncMock(side_effect=failure())
        service._send_error = AsyncMock()
        if failure is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                await service._fire_job(claimed)
        else:
            await service._fire_job(claimed)
        saved = await repo.get_job(job.job_id)
        assert not saved.is_active and saved.claimed_at is None
        assert saved.next_fire_at == job.next_fire_at
        assert saved.run_count == saved.failure_count == 0
        assert not await claim(repo)
        runner.run.assert_awaited_once()
        service._execute_agent_fire.assert_awaited_once()
    finally:
        await db.close()


@pytest.mark.parametrize("backend", ["python", "rust"])
async def test_scheduler_stop_timeout_settles_interrupted_script(tmp_path, backend):
    if backend == "rust":
        pytest.importorskip("nahida_exec_native")
    marker = tmp_path / "started"
    cmd = script(
        tmp_path,
        f"import pathlib, time\npathlib.Path({str(marker)!r}).touch()\ntime.sleep(20)\n",
    )
    runner = ExecRunner(runner_backend=backend, min_available_memory_mb=0)
    assert runner._unavailable_error is None
    db = DatabaseEngine(tmp_path / "stop_settle.db")
    await db.initialize()
    repo = CronRepository(db)
    service = SchedulerService(
        repo,
        config=SchedulerConfig(poll_interval_seconds=0.05, job_timeout_seconds=0.2),
        exec_runner=runner,
    )
    service._send_error = AsyncMock()
    try:
        job = replace(
            _job(),
            executor_type="script_then_agent",
            script_command=cmd,
            script_working_dir=str(tmp_path),
            script_timeout_seconds=20,
            timeout_seconds=30,
        )
        await repo.insert_job(job)
        await service.start()
        async with asyncio.timeout(8):
            while not marker.exists():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(service.stop(), timeout=15)
        await runner.close()
        await db.close()

        await db.initialize()
        saved = await repo.get_job(job.job_id)
        assert saved is not None
        assert not saved.is_active
        assert saved.claimed_at is None
        assert saved.last_error == "script_interrupted"
        assert saved.run_count == 0
        assert saved.failure_count == 0
    finally:
        await service.stop()
        await runner.close()
        await db.close()
