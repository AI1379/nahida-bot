"""Fairness, cancellation races and deadline inheritance for shared admission."""

import asyncio
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psutil
import pytest

from nahida_bot.core.exec_runner import ExecResult, ExecRunner
from nahida_bot.core.task_runtime import (
    AdmissionError,
    ExecutionAdmission,
    deadline_scope,
    remaining_seconds,
)


async def test_owner_round_robin_does_not_drain_hot_owner_first():
    pool = ExecutionAdmission(1, 32, 16)
    order = []

    async def work(owner, label):
        async with pool.slot(owner, "interactive", 1):
            order.append(label)

    async with pool.slot("blocker", "interactive", 1):
        tasks = [
            asyncio.create_task(work(owner, label))
            for owner, label in [("hot", "hot1"), ("hot", "hot2"), ("other", "other")]
        ]
        await asyncio.sleep(0)
    await asyncio.gather(*tasks)
    assert order == ["hot1", "other", "hot2"]
    assert pool.snapshot == {"capacity": 1, "running": 0, "queued": 0, "quarantined": 0}


async def test_background_and_maintenance_progress_under_interactive_load():
    pool = ExecutionAdmission(1, 64, 32)
    order = []

    async def work(service_class):
        async with pool.slot(service_class, service_class, 1):
            order.append(service_class)

    async with pool.slot("blocker", "interactive", 1):
        tasks = [
            asyncio.create_task(work(service_class))
            for service_class in ("interactive", "background", "maintenance")
            for _ in range(8)
        ]
        await asyncio.sleep(0)
    await asyncio.gather(*tasks)
    assert Counter(order[:7]) == {"interactive": 4, "background": 2, "maintenance": 1}


@pytest.mark.parametrize("when", ["queued", "granted"])
async def test_cancelled_ticket_never_leaks_a_slot(when):
    pool = ExecutionAdmission(1, 8, 4)
    executed = False

    async def work():
        nonlocal executed
        async with pool.slot("other", "background", 1):
            executed = True

    async with pool.slot("first", "interactive", 1):
        task = asyncio.create_task(work())
        await asyncio.sleep(0)
        if when == "queued":
            task.cancel()
    if when == "granted":
        # Grant occurred synchronously, but the waiter has not resumed yet.
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not executed
    async with pool.slot("next", "interactive", 1):
        assert pool.snapshot["running"] == 1
    assert pool.snapshot["queued"] == pool.snapshot["running"] == 0


async def test_queue_bounds_and_timeout_do_not_start_work():
    pool = ExecutionAdmission(1, 2, 1)

    async def wait(owner, timeout):
        async with pool.slot(owner, "background", timeout):
            pytest.fail("Queued work must not execute")

    async with pool.slot("running", "interactive", 1):
        first = asyncio.create_task(wait("one", 0.02))
        await asyncio.sleep(0)
        with pytest.raises(AdmissionError, match="queue is full"):
            await wait("one", 1)
        second = asyncio.create_task(wait("two", 1))
        await asyncio.sleep(0)
        with pytest.raises(AdmissionError, match="queue is full"):
            await wait("three", 1)
        with pytest.raises(AdmissionError) as expired:
            await first
        assert expired.value.code == "queue_timeout"
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
    assert pool.snapshot["queued"] == pool.snapshot["running"] == 0


def test_nested_deadline_cannot_extend_parent_and_resets():
    assert remaining_seconds() is None
    with deadline_scope(10):
        with deadline_scope(100):
            assert 0 < remaining_seconds() <= 10
        with deadline_scope(1):
            assert 0 < remaining_seconds() <= 1
    assert remaining_seconds() is None


async def test_managed_background_task_does_not_inherit_tool_deadline():
    from nahida_bot.core.tasks import TaskManager

    async def observe():
        return remaining_seconds()

    manager = TaskManager()
    try:
        with deadline_scope(0.01):
            task = manager.spawn("background", observe(), owner="test")
        assert await task is None
    finally:
        await manager.shutdown()


async def test_runner_queue_timeout_does_not_invoke_executor(monkeypatch):
    runner = ExecRunner(
        max_concurrency=1, queue_timeout_seconds=0.02, min_available_memory_mb=0
    )
    execute = AsyncMock(return_value=ExecResult(0))
    monkeypatch.setattr(runner, "_run", execute)
    async with runner.admission.slot("first", "interactive", 1):
        result = await runner.run("queued", timeout=5, cwd=None, env=None)
    assert result.termination_reason == "queue_timeout"
    assert result.started is False
    execute.assert_not_awaited()


async def test_parent_budget_reduces_execution_after_queueing(monkeypatch):
    runner = ExecRunner(min_available_memory_mb=0)
    execute = AsyncMock(return_value=ExecResult(0))
    monkeypatch.setattr(runner, "_run", execute)
    with deadline_scope(0.1):
        result = await runner.run("short parent", timeout=600, cwd=None, env=None)
    assert result.succeeded
    assert 0 < execute.call_args.kwargs["timeout"] < 0.1
    assert result.execution_timeout_seconds == execute.call_args.kwargs["timeout"]


async def test_memory_reservations_prevent_concurrent_over_admission(monkeypatch):
    runner = ExecRunner(
        max_concurrency=2,
        memory_limit_mb=100,
        min_available_memory_mb=50,
        queue_timeout_seconds=0.03,
    )
    monkeypatch.setattr(
        "psutil.virtual_memory", lambda: SimpleNamespace(available=200 * 1024**2)
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def execute(*args, **kwargs):
        entered.set()
        await release.wait()
        return ExecResult(0)

    monkeypatch.setattr(runner, "_run", execute)
    first = asyncio.create_task(runner.run("first", timeout=5, cwd=None, env=None))
    await entered.wait()
    try:
        result = await runner.run("second", timeout=5, cwd=None, env=None)
        assert result.termination_reason == "host_memory_pressure"
        assert result.started is False
    finally:
        release.set()
        await first
    assert (await runner.run("after release", timeout=5, cwd=None, env=None)).succeeded


async def test_light_command_does_not_reserve_its_rss_ceiling(monkeypatch):
    host = SimpleNamespace(available=384 * 1024**2)
    monkeypatch.setattr("psutil.virtual_memory", lambda: host)
    runner = ExecRunner(queue_timeout_seconds=0.03)
    execute = AsyncMock(return_value=ExecResult(0))
    monkeypatch.setattr(runner, "_run", execute)
    assert (await runner.run("small", timeout=5, cwd=None, env=None)).succeeded
    assert runner._limits["memory_bytes"] == 512 * 1024**2
    assert runner._limits["reserve_bytes"] == 256 * 1024**2
    host.available -= 1
    refused = await runner.run("small", timeout=5, cwd=None, env=None)
    assert refused.termination_reason == "host_memory_pressure"
    assert refused.started is False
    execute.assert_awaited_once()


def test_startup_estimate_and_rss_credit_are_bounded(monkeypatch):
    host = SimpleNamespace(available=(128 + 64 + 16) * 1024**2)
    monkeypatch.setattr("psutil.virtual_memory", lambda: host)
    runner = ExecRunner(
        startup_memory_mb=64, min_available_memory_mb=128, memory_limit_mb=768
    )
    proc = Mock()
    proc.memory_info.return_value.rss = 12 * 1024**2
    child = Mock()
    child.memory_info.return_value.rss = 36 * 1024**2
    proc.children.return_value = [child]
    runner._processes[object()] = proc
    # 128 for the host, 64 to start and only 16 left for the observed command.
    assert runner._memory_available(1)
    host.available -= 1
    assert not runner._memory_available(1)
    child.memory_info.return_value.rss = 400 * 1024**2
    assert runner._memory_available(1)
    # A large RSS must never erase a different lease's reservation.
    assert not runner._memory_available(2)
    child.memory_info.side_effect = psutil.NoSuchProcess(123)
    assert not runner._memory_available(1)
    assert ExecRunner(memory_limit_mb=32).startup_memory_mb == 32


async def test_explicit_limits_and_opt_out_are_respected(monkeypatch):
    probe = Mock(return_value=SimpleNamespace(available=1023 * 1024**2))
    monkeypatch.setattr("psutil.virtual_memory", probe)
    runner = ExecRunner(
        startup_memory_mb=512,
        min_available_memory_mb=512,
        max_concurrency=1,
        queue_timeout_seconds=0.02,
    )
    assert runner.admission.snapshot["capacity"] == 1
    assert (await runner.run("blocked", timeout=1, cwd=None, env=None)).started is False
    runner = ExecRunner(min_available_memory_mb=0)
    probe.reset_mock()
    monkeypatch.setattr(runner, "_run", AsyncMock(return_value=ExecResult(0)))
    assert (await runner.run("allowed", timeout=1, cwd=None, env=None)).succeeded
    probe.assert_not_called()


async def test_memory_wait_uses_same_queue_and_wakes_without_a_release(monkeypatch):
    host = SimpleNamespace(available=0)
    monkeypatch.setattr("psutil.virtual_memory", lambda: host)
    runner = ExecRunner(
        max_concurrency=2, max_queued_per_owner=1, queue_timeout_seconds=2
    )
    execute = AsyncMock(return_value=ExecResult(0))
    monkeypatch.setattr(runner, "_run", execute)
    task = asyncio.create_task(runner.run("small", timeout=5, cwd=None, env=None))
    await asyncio.sleep(0)
    try:
        assert runner.admission.snapshot["running"] == 0
        assert runner.admission.snapshot["queued"] == 1
        blocked = await runner.run("same owner", timeout=5, cwd=None, env=None)
        assert blocked.termination_reason == "queue_full"
        execute.assert_not_awaited()
        host.available = 400 * 1024**2
        result = await asyncio.wait_for(task, 3)
        assert result.succeeded and result.queue_wait_seconds > 0
        execute.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_concurrent_grants_count_unstarted_commands_once(monkeypatch):
    host = SimpleNamespace(available=0)
    monkeypatch.setattr("psutil.virtual_memory", lambda: host)
    runner = ExecRunner(max_concurrency=4, queue_timeout_seconds=3)
    release = asyncio.Event()
    started = asyncio.Queue()

    async def execute(command, **kwargs):
        started.put_nowait(command)
        await release.wait()
        return ExecResult(0)

    monkeypatch.setattr(runner, "_run", execute)
    tasks = [
        asyncio.create_task(runner.run(str(i), timeout=5, cwd=None, env=None))
        for i in range(4)
    ]
    try:
        await asyncio.sleep(0)
        assert runner.admission.snapshot["queued"] == 4
        # The timer can grant two slots in the same event loop tick, before
        # either waiter has resumed and registered its supervisor.
        host.available = (256 + 2 * 128) * 1024**2
        await asyncio.wait_for(started.get(), 2)
        await asyncio.wait_for(started.get(), 2)
        assert runner.admission.snapshot["running"] == 2
        assert runner.admission.snapshot["queued"] == 2
        release.set()
        assert all(r.succeeded for r in await asyncio.gather(*tasks))
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_cancel_memory_wait_and_respect_parent_deadline(monkeypatch):
    host = SimpleNamespace(available=0)
    monkeypatch.setattr("psutil.virtual_memory", lambda: host)
    runner = ExecRunner(queue_timeout_seconds=5)
    execute = AsyncMock(return_value=ExecResult(0))
    monkeypatch.setattr(runner, "_run", execute)
    task = asyncio.create_task(runner.run("cancel", timeout=5, cwd=None, env=None))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with deadline_scope(0.03):
        result = await asyncio.wait_for(
            runner.run("expired", timeout=5, cwd=None, env=None), 1
        )
    assert result.termination_reason == "host_memory_pressure"
    assert result.started is False
    assert (
        runner.admission.snapshot["running"] == runner.admission.snapshot["queued"] == 0
    )
    execute.assert_not_awaited()
    host.available = 512 * 1024**2
    assert (await runner.run("next", timeout=5, cwd=None, env=None)).succeeded
    execute.assert_awaited_once()


async def test_uncertain_cleanup_does_not_reuse_execution_slot(monkeypatch):
    runner = ExecRunner(
        max_concurrency=1, min_available_memory_mb=0, queue_timeout_seconds=0.01
    )
    execute = AsyncMock(
        return_value=ExecResult(
            termination_reason="cleanup_failed", started=True, cleanup_succeeded=False
        )
    )
    monkeypatch.setattr(runner, "_run", execute)
    result = await runner.run("failed cleanup", timeout=5, cwd=None, env=None)
    assert result.termination_reason == "cleanup_failed"
    assert runner.admission.snapshot["quarantined"] == 1
    refused = await runner.run("must wait", timeout=5, cwd=None, env=None)
    assert refused.termination_reason == "execution_unavailable"
    execute.assert_awaited_once()


async def test_last_quarantine_fails_waiters_and_later_work_recovers():
    pool = ExecutionAdmission(1, 10, 10)

    async def wait():
        async with pool.slot("other", "interactive", 30):
            pytest.fail("a quarantined slot was granted")

    async with pool.slot("owner", "interactive", 1) as lease:
        waiting = asyncio.create_task(wait())
        await asyncio.sleep(0)
        assert pool.snapshot["queued"] == 1
        pool.quarantine(lease)
    with pytest.raises(AdmissionError) as err:
        await asyncio.wait_for(waiting, 1)
    assert err.value.code == "execution_unavailable"
    pool.release_quarantine(lease)
    async with pool.slot("next", "interactive", 1):
        assert pool.snapshot == dict(capacity=1, running=1, quarantined=0, queued=0)


async def test_recheck_delayed_cleanup_before_admission(monkeypatch):
    runner = ExecRunner(max_concurrency=4, min_available_memory_mb=0)
    delayed = ExecResult(
        termination_reason="cleanup_failed",
        started=True,
        cleanup_succeeded=False,
        cleanup_watch=[(123, 1.0)],
    )
    execute = AsyncMock(side_effect=[delayed] * 4 + [ExecResult(returncode=0)])
    monkeypatch.setattr(runner, "_run", execute)
    check = Mock(return_value=False)
    monkeypatch.setattr("nahida_bot.core.exec_runner.cleanup_confirmed", check)
    for _ in range(4):
        assert (await runner.run("fake", timeout=1, cwd=None, env=None)).started
    blocked = await runner.run("blocked", timeout=1, cwd=None, env=None)
    assert blocked.termination_reason == "execution_unavailable"
    assert runner.admission.snapshot["quarantined"] == 4
    assert execute.await_count == 4
    check.return_value = True
    result = await runner.run("recovered", timeout=1, cwd=None, env=None)
    assert result.succeeded and execute.await_count == 5
    assert runner.admission.snapshot["quarantined"] == 0
    assert not runner._processes


async def test_oversized_payload_is_rejected_before_queueing(monkeypatch):
    runner = ExecRunner(min_available_memory_mb=0)
    execute = AsyncMock()
    monkeypatch.setattr(runner, "_run", execute)
    result = await runner.run("x" * (1024 * 1024), timeout=5, cwd=None, env=None)
    assert result.termination_reason == "request_too_large"
    assert result.started is False
    execute.assert_not_awaited()
    assert runner.admission.snapshot["queued"] == 0
