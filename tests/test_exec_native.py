"""Installed-wheel tests. No network, wall-clock schedules or live actions."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock

import psutil
import pytest

from nahida_bot.core.exec_runner import ExecAttempt, ExecOutcome, ExecRunner
from nahida_bot.core.exec_state import ExecProof
from nahida_bot.core.task_runtime import deadline_scope
from nahida_bot.scheduler.fire import Stop, decide_script
from tests.test_exec_runner import script


@pytest.fixture
def native():
    if sys.platform not in {"linux", "win32"}:
        pytest.skip("Unsupported platform")
    pytest.importorskip("nahida_exec_native")

    def build(**options):
        runner = ExecRunner(
            runner_backend="rust",
            **({"min_available_memory_mb": 0, "max_concurrency": 1} | options),
        )
        assert runner._unavailable_error is None
        assert not hasattr(runner, "_pool")
        return runner

    return build


def test_canonical_policy_matches_offline_model():
    from runtime.design import test_execution_state as reference

    refusals = {
        "RESOURCE": ExecOutcome.DEFERRED,
        "INVALID": ExecOutcome.REJECTED,
        "STOP": None,
    }
    count = 0
    for proof, cleanup, reason, stop, grant in product(
        reference.Proof,
        reference.Cleanup,
        [None, *reference.Reason],
        reference.Stop,
        [False, True],
    ):
        try:
            snapshot = reference.Snapshot(proof, cleanup, reason)
        except ValueError:
            continue
        expected = reference.after_script(snapshot, stop, fallback_allowed=grant)
        actual = decide_script(
            ExecProof[proof.name],
            cleanup_confirmed=cleanup is reference.Cleanup.CONFIRMED,
            refusal=refusals[reason.name] if reason else ExecOutcome.INDETERMINATE,
            stop=Stop[stop.name],
            fallback_allowed=grant,
        )
        assert actual.name == expected.name, (snapshot, stop, grant)
        count += 1
    assert count == 240


async def test_no_python_fallback_on_missing_extension(monkeypatch):
    monkeypatch.setitem(sys.modules, "nahida_exec_native", None)
    runner = ExecRunner(runner_backend="rust")
    runner._python_run = AsyncMock()
    result = await runner.run("never launched", timeout=3, cwd=None, env=None)
    assert (
        result.termination_reason == "execution_unavailable" and result.started is False
    )
    runner._python_run.assert_not_awaited()


async def test_no_python_fallback_on_incompatible_api_version(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "nahida_exec_native", SimpleNamespace(API_VERSION=999)
    )
    runner = ExecRunner(runner_backend="rust")
    runner._python_run = AsyncMock()
    result = await runner.run("never launched", timeout=3, cwd=None, env=None)
    assert (
        result.termination_reason == "execution_unavailable" and result.started is False
    )
    assert "API" in result.error
    runner._python_run.assert_not_awaited()


async def test_native_validation_error_keeps_attempt_local(native):
    runner = native()
    attempt = ExecAttempt()
    with pytest.raises(ValueError):
        await runner.run(
            "echo bad",
            timeout=5,
            cwd=None,
            env=None,
            service_class="unknown",  # type: ignore[arg-type]
            attempt=attempt,
        )
    assert attempt.snapshot().proof is ExecProof.LOCAL
    assert not attempt.snapshot().may_have_run


async def test_queue_deadline_cancel_and_drain(native, tmp_path):
    runner = native(max_queued=3, max_queued_per_owner=1, queue_timeout_seconds=4)
    marker = tmp_path / "ready"
    command = script(
        tmp_path,
        f"import pathlib,time; pathlib.Path({str(marker)!r}).touch(); time.sleep(20)",
    )
    attempt = ExecAttempt()
    active = asyncio.create_task(
        runner.run(command, timeout=30, cwd=None, env=None, attempt=attempt)
    )
    tasks = [active]
    try:
        async with asyncio.timeout(8):
            while not marker.exists():
                await asyncio.sleep(0.01)
        queued = ExecAttempt()
        pending = asyncio.create_task(
            runner.run(
                "echo queued", timeout=5, cwd=None, env=None, owner="A", attempt=queued
            )
        )
        tasks.append(pending)
        await asyncio.sleep(0)
        assert runner.admission.snapshot["queued"] == 1
        assert queued.snapshot().proof is ExecProof.LOCAL
        assert attempt.snapshot().proof is ExecProof.DISPATCHED
        result = await runner.run("echo full", owner="A", timeout=5, cwd=None, env=None)
        assert result.termination_reason == "queue_full"
        with deadline_scope(0.15):
            result = await runner.run(
                "echo late", owner="B", timeout=5, cwd=None, env=None
            )
        assert result.termination_reason == "queue_timeout" and result.started is False
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert queued.snapshot().proof is ExecProof.LOCAL
        assert runner.admission.snapshot["queued"] == 0
        await asyncio.wait_for(runner.close(), timeout=12)
        await active
        assert attempt.snapshot().proof is ExecProof.STARTED
        assert runner.admission.snapshot == dict(
            capacity=1, queued=0, running=0, quarantined=0
        )
        assert (
            await runner.run("echo closed", timeout=2, cwd=None, env=None)
        ).termination_reason == "execution_unavailable"
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_native_preflight_budgets_and_pressure(native):
    runner = native(min_available_memory_mb=2**36, queue_timeout_seconds=0.05)
    assert runner.tool_budget_seconds(90) == 120.05
    assert runner.resolve_tool_timeout(9000) == 900
    assert (
        await runner.run("x" * 1048576, timeout=1, cwd=None, env=None)
    ).termination_reason == "request_too_large"
    blocked = await runner.run("echo no", timeout=1, cwd=None, env=None)
    assert blocked.termination_reason == "host_memory_pressure"
    assert blocked.outcome is ExecOutcome.DEFERRED
    assert runner.admission.snapshot["running"] == 0


async def test_native_quarantine_rechecks_original_identity_only(
    native, monkeypatch, tmp_path
):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time;time.sleep(30)"
    )
    try:
        reply = dict(
            returncode=None,
            stdout="",
            stderr="",
            termination_reason="cleanup_failed",
            started=True,
            cleanup_succeeded=False,
            cleanup_watch=[[process.pid, psutil.Process(process.pid).create_time()]],
            truncated=False,
            error="test",
            peak_rss_bytes=0,
        )
        marker = tmp_path / "invocations"
        stub = (
            "import sys,pathlib\nsys.stdin.readline()\n"
            f"with pathlib.Path({str(marker)!r}).open('a') as f: f.write('X')\n"
            f"print({json.dumps(reply)!r})"
        )
        monkeypatch.setattr(
            ExecRunner, "_supervisor_command", lambda self: [sys.executable, "-c", stub]
        )
        runner = native()

        async def run():
            return await runner.run("fixture", timeout=5, cwd=None, env=None)

        assert (await run()).outcome is ExecOutcome.INDETERMINATE
        assert runner.admission.snapshot["quarantined"] == 1
        assert (await run()).termination_reason == "execution_unavailable"
        assert marker.read_text() == "X"
        process.kill()
        await process.wait()
        assert (await run()).termination_reason == "cleanup_failed"
        assert marker.read_text() == "XX"
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def test_native_parallel_commands_are_really_concurrent(native, tmp_path):
    runner = native(max_concurrency=2)

    def task(name, other):
        source = f"""import pathlib,time
pathlib.Path({name!r}).touch()
while not pathlib.Path({other!r}).exists(): time.sleep(.02)
"""
        return runner.run(
            script(tmp_path, source), timeout=5, cwd=str(tmp_path), env=dict(os.environ)
        )

    results = await asyncio.gather(task("one", "two"), task("two", "one"))
    assert all(r.succeeded for r in results)
    assert not runner.admission.snapshot["running"]


async def test_native_service_class_weights_and_owner_fairness(native, tmp_path):
    runner = native(
        max_concurrency=1,
        max_queued=8,
        max_queued_per_owner=4,
        queue_timeout_seconds=15,
    )
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    log = tmp_path / "order.log"
    blocker_cmd = script(
        tmp_path,
        f"""import pathlib, time
pathlib.Path({str(ready)!r}).touch()
while not pathlib.Path({str(release)!r}).exists():
    time.sleep(0.02)
""",
    )

    def record_cmd(tag: str) -> str:
        line = f"{tag}\n"
        return script(
            tmp_path,
            f"""import pathlib
with pathlib.Path({str(log)!r}).open('a', encoding='utf-8') as f:
    f.write({line!r})
""",
        )

    blocker = asyncio.create_task(
        runner.run(
            blocker_cmd,
            timeout=15,
            cwd=str(tmp_path),
            env=dict(os.environ),
            owner="blocker",
            service_class="interactive",
        )
    )
    tasks = [blocker]
    try:
        async with asyncio.timeout(8):
            while not ready.exists():
                await asyncio.sleep(0.01)

        queued_specs = [
            ("bg", "bg_owner", "background"),
            ("maint", "m_owner", "maintenance"),
            ("i_a1", "owner_a", "interactive"),
            ("i_a2", "owner_a", "interactive"),
            ("i_b1", "owner_b", "interactive"),
        ]
        for expected_queued, (tag, owner, service_class) in enumerate(
            queued_specs, start=1
        ):
            tasks.append(
                asyncio.create_task(
                    runner.run(
                        record_cmd(tag),
                        timeout=10,
                        cwd=str(tmp_path),
                        env=dict(os.environ),
                        owner=owner,
                        service_class=service_class,  # type: ignore[arg-type]
                    )
                )
            )
            async with asyncio.timeout(5):
                while runner.admission.snapshot["queued"] < expected_queued:
                    await asyncio.sleep(0.005)

        release.touch()
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=20)
        assert all(r.succeeded for r in results)
        assert log.read_text(encoding="utf-8").splitlines() == [
            "bg",
            "i_a1",
            "maint",
            "i_b1",
            "i_a2",
        ]
    finally:
        release.touch()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runner.close()
