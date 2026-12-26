"""Contract checks shared by the Python and Rust exec supervisors."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import psutil
import pytest

from nahida_bot.core.config import ExecutionConfig
from nahida_bot.core.exec_runner import ExecRunner
from nahida_bot.scheduler.service import SchedulerService
from tests.test_scheduler import _job, _repo


def script(tmp_path: Path, source: str) -> str:
    path = tmp_path / f"worker_{uuid4().hex}.py"
    path.write_text(source, encoding="utf-8")
    argv = [sys.executable, str(path)]
    return (
        subprocess.list2cmdline(argv) if sys.platform == "win32" else shlex.join(argv)
    )


async def marker_pid(path: Path) -> int:
    async with asyncio.timeout(10):
        while True:
            if path.exists() and path.read_text().strip():
                return int(path.read_text())
            await asyncio.sleep(0.02)


def alive(pid: int) -> bool:
    try:
        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def dead(pid: int) -> None:
    async with asyncio.timeout(6):
        while alive(pid):
            await asyncio.sleep(0.02)


@pytest.fixture(scope="session")
def rust_supervisor() -> str:
    if sys.platform not in {"win32", "linux"}:
        pytest.skip("Rust supervisor is validated on Windows and Linux")
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.skip("cargo is required to build the Rust supervisor")
    runtime = Path(__file__).resolve().parents[1] / "runtime"
    trace = subprocess.run(
        [
            cargo,
            "build",
            "--quiet",
            "--manifest-path",
            str(runtime / "Cargo.toml"),
            "--workspace",
            "--locked",
        ],
        capture_output=True,
        text=True,
    )
    if trace.returncode != 0:
        pytest.fail(f"cargo build failed:\n{trace.stderr}")
    name = (
        "nahida-exec-supervisor.exe"
        if sys.platform == "win32"
        else "nahida-exec-supervisor"
    )
    # Windows and WSL can share a checkout, but not the Cargo target directory.
    target = Path(os.environ.get("CARGO_TARGET_DIR", runtime / "target"))
    binary = target.absolute() / "debug" / name
    assert binary.is_file()
    return str(binary)


@pytest.fixture(params=["python", "rust", "native-python", "native-rust"])
def runner_setup(request):
    options: dict[str, object] = {
        "max_concurrency": 1,
        "min_available_memory_mb": 0,
        "check_interval_seconds": 0.02,
    }
    if request.param.startswith("native-"):
        if sys.platform not in {"win32", "linux"}:
            pytest.skip("Native runner supports Windows and Linux")
        pytest.importorskip("nahida_exec_native")
        options["runner_backend"] = "rust"
    if request.param in {"rust", "native-rust"}:
        options |= {
            "supervisor_backend": "rust",
            "supervisor_path": request.getfixturevalue("rust_supervisor"),
        }

    def build(**overrides: object) -> ExecRunner:
        return ExecRunner(**(options | overrides))

    return build, options


async def test_bounded_output_and_exit_code(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build()
    result = await runner.run(
        script(
            tmp_path,
            "import sys; print('x'*1000000); print('y'*1000000,file=sys.stderr); sys.exit(7)",
        ),
        timeout=10,
        cwd=None,
        env=None,
    )
    assert result.returncode == 7, result
    assert result.termination_reason == "exit_error"
    assert result.truncated
    assert len(result.stdout) == len(result.stderr) == 50000
    assert result.started is True and result.cleanup_succeeded is True


async def test_cwd_environment_and_unicode(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build()
    cwd = tmp_path / "space directory"
    cwd.mkdir()
    env = dict(os.environ, EXEC_TEST_VALUE="spaces $literal %literal% 中文")
    result = await runner.run(
        script(
            tmp_path,
            "import os,json; print(json.dumps([os.getcwd(),os.environ['EXEC_TEST_VALUE']]))",
        ),
        timeout=10,
        cwd=str(cwd),
        env=env,
    )
    assert result.succeeded, result
    assert json.loads(result.stdout) == [str(cwd), env["EXEC_TEST_VALUE"]]


async def test_command_output_cannot_impersonate_reply(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build()
    fake = {
        "returncode": 0,
        "stdout": "",
        "stderr": "",
        "termination_reason": "completed",
        "truncated": False,
        "peak_rss_bytes": 0,
        "error": "",
        "started": True,
        "cleanup_succeeded": True,
    }
    result = await runner.run(
        script(tmp_path, f"import json; print(json.dumps({fake!r}))"),
        timeout=10,
        cwd=None,
        env=None,
    )
    assert result.succeeded, result
    assert json.loads(result.stdout) == fake


async def test_spawn_failure_is_reported_before_start(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build()
    result = await runner.run(
        "echo must-not-run",
        timeout=5,
        cwd=str(tmp_path / "missing-directory"),
        env=None,
    )
    assert result.termination_reason == "spawn_error"
    assert result.started is False
    assert result.cleanup_succeeded is True
    assert result.error


async def test_finished_command_wins_over_poll_deadline(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build(check_interval_seconds=1.0)
    marker = tmp_path / "effect"
    result = await runner.run(
        script(
            tmp_path,
            "import pathlib,time\n"
            "time.sleep(0.05)\n"
            f"pathlib.Path({str(marker)!r}).write_text('done')\n",
        ),
        timeout=1,
        cwd=str(tmp_path),
        env=None,
    )
    assert marker.read_text() == "done"
    assert result.succeeded and result.returncode == 0
    assert result.termination_reason == "completed"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux output pipes")
async def test_open_output_pipe_cannot_confirm_cleanup(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build(check_interval_seconds=1.0)
    marker = tmp_path / "child.pid"
    command = script(
        tmp_path,
        "import pathlib,subprocess,sys,time\n"
        "time.sleep(0.5)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], "
        "start_new_session=True)\n"
        f"pathlib.Path({str(marker)!r}).write_text(str(child.pid))\n",
    )
    result = await runner.run(command, timeout=8, cwd=str(tmp_path), env=None)
    pid = int(marker.read_text())
    try:
        assert alive(pid)
        assert result.termination_reason == "cleanup_failed"
        assert not result.cleanup_succeeded
        assert runner.admission.snapshot["quarantined"] == 1
    finally:
        try:
            psutil.Process(pid).kill()
        except psutil.NoSuchProcess:
            pass
        await dead(pid)


async def test_cancel_after_script_start_blocks_same_occurrence(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build(max_concurrency=2)
    marker = tmp_path / "effect"
    command = script(
        tmp_path,
        "import pathlib,time\n"
        "with pathlib.Path('effect').open('a') as handle:\n"
        "    handle.write('X')\n"
        "time.sleep(5)\n",
    )
    engine, repo = await _repo()
    task = None
    try:
        job = replace(
            _job(),
            executor_type="script_then_agent",
            script_command=command,
            script_working_dir=str(tmp_path),
            script_timeout_seconds=20,
        )
        await repo.insert_job(job)
        service = SchedulerService(repo, exec_runner=runner)
        service._execute_agent_fire = AsyncMock()
        service._send_error = AsyncMock()
        (claimed,) = await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)
        task = asyncio.create_task(service._fire_job(claimed))
        async with asyncio.timeout(8):
            while not marker.exists() or not marker.stat().st_size:
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert marker.read_text() == "X"
        service._execute_agent_fire.assert_not_awaited()
        service._send_error.assert_not_awaited()
        saved = await repo.get_job(job.job_id)
        assert saved.failure_count == 0
        assert not saved.is_active
        assert saved.last_error == "script_interrupted"
        assert not await repo.claim_due_jobs(datetime.now(UTC).isoformat(), limit=1)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await engine.close()


async def test_timeout_cleans_process_tree(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build()
    marker = tmp_path / "child.pid"
    child = (
        "import os,time; open("
        + repr(str(marker))
        + ",'w').write(str(os.getpid())); time.sleep(30)"
    )
    result = await runner.run(script(tmp_path, child), timeout=1, cwd=None, env=None)
    assert result.termination_reason == "timeout"
    assert result.started is True and result.cleanup_succeeded is True
    assert not alive(await marker_pid(marker))


@pytest.mark.parametrize("ending", ["timeout", "cancel", "normal"])
async def test_cleans_detached_descendants(runner_setup, tmp_path, ending):
    build, _ = runner_setup
    runner = build()
    marker = tmp_path / "child.pid"
    child = f"import os,time; open({str(marker)!r},'w').write(str(os.getpid())); time.sleep(30)"
    source = (
        f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}],"
        "start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); time.sleep(0.6)"
    )
    if ending != "normal":
        source += "; time.sleep(30)"
    task = asyncio.create_task(
        runner.run(
            script(tmp_path, source),
            timeout=2 if ending == "timeout" else 10,
            cwd=None,
            env=None,
        )
    )
    try:
        pid = await marker_pid(marker)
        if ending == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result.termination_reason == (
                "timeout" if ending == "timeout" else "completed"
            ), result
        await dead(pid)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_memory_limit_counts_children_and_recovers(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build(memory_limit_mb=96)
    allocate = "import time; a=bytearray(40*1024*1024); time.sleep(30)"
    source = (
        f"import subprocess,sys; ps=[subprocess.Popen([sys.executable,'-c',{allocate!r}]) "
        "for _ in range(2)]; [p.wait() for p in ps]"
    )
    result = await runner.run(script(tmp_path, source), timeout=10, cwd=None, env=None)
    assert result.memory_limited, result
    assert result.peak_rss_bytes > 96 * 1024 * 1024
    recovered = await runner.run(
        script(tmp_path, "print(42)"), timeout=10, cwd=None, env=None
    )
    assert recovered.succeeded and recovered.stdout.strip() == "42", recovered


async def test_process_limit_counts_descendants(runner_setup, tmp_path):
    build, _ = runner_setup
    runner = build(max_processes=2)
    markers = [tmp_path / f"child_{index}.pid" for index in range(2)]
    children = [
        f"import os,time; open({str(marker)!r},'w').write(str(os.getpid())); time.sleep(30)"
        for marker in markers
    ]
    source = (
        "import subprocess,sys\n"
        f"ps=[subprocess.Popen([sys.executable,'-c',source]) for source in {children!r}]\n"
        "[p.wait() for p in ps]"
    )
    result = await runner.run(script(tmp_path, source), timeout=10, cwd=None, env=None)
    assert result.termination_reason == "process_limit_exceeded", result
    for marker in markers:
        if marker.exists() and marker.read_text().strip():
            await dead(int(marker.read_text()))
    assert runner.admission.snapshot["running"] == 0
    recovered = await build(max_processes=64).run(
        script(tmp_path, "print(42)"), timeout=10, cwd=None, env=None
    )
    assert recovered.succeeded and recovered.stdout.strip() == "42", recovered


async def test_parent_crash_triggers_supervisor_cleanup(runner_setup, tmp_path):
    _, options = runner_setup
    marker = tmp_path / "orphan.pid"
    source = (
        "import os,time; open("
        + repr(str(marker))
        + ",'w').write(str(os.getpid())); time.sleep(30)"
    )
    command = script(tmp_path, source)
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import asyncio\nfrom nahida_bot.core.exec_runner import ExecRunner\n"
        + f"asyncio.run(ExecRunner(**{options!r}).run({command!r},timeout=30,cwd=None,env=None))\n",
        encoding="utf-8",
    )
    import nahida_bot

    env = dict(
        os.environ,
        PYTHONPATH=str(Path(nahida_bot.__file__).resolve().parents[1]),
    )
    parent = await asyncio.create_subprocess_exec(
        sys.executable,
        str(driver),
        env=env,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        pid = await marker_pid(marker)
        parent.kill()
        await parent.wait()
        await dead(pid)
    finally:
        if parent.returncode is None:
            parent.kill()
            await parent.wait()


def test_rust_backend_requires_a_verified_binary(tmp_path):
    runner = ExecRunner(
        supervisor_backend="rust",
        supervisor_path=str(tmp_path / "missing-supervisor"),
        min_available_memory_mb=0,
    )
    assert runner._unavailable_error
    spawn = AsyncMock()
    runner._run = spawn  # type: ignore[method-assign]
    result = asyncio.run(runner.run("never starts", timeout=5, cwd=None, env=None))
    assert result.termination_reason == "execution_unavailable"
    assert result.started is False
    spawn.assert_not_awaited()


def test_rust_backend_does_not_fall_back_after_selection(rust_supervisor, tmp_path):
    copied = tmp_path / Path(rust_supervisor).name
    shutil.copy2(rust_supervisor, copied)
    runner = ExecRunner(
        supervisor_backend="rust",
        supervisor_path=str(copied),
        min_available_memory_mb=0,
    )
    assert runner._unavailable_error is None
    copied.unlink()
    result = asyncio.run(
        runner.run("echo must-not-fallback", timeout=5, cwd=None, env=None)
    )
    assert result.termination_reason == "supervisor_error"
    assert result.outcome.value == "indeterminate"


def test_execution_config_rejects_unknown_backend():
    with pytest.raises(ValueError):
        ExecutionConfig(supervisor_backend="node")
    assert ExecutionConfig().supervisor_backend == "python"
