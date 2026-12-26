"""Tests for the M3 Rust startup entrypoint (`nahida-runtime`) and Python host integration."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from nahida_bot.cli import app as cli_app
from nahida_bot.core.embedded_host import EmbeddedHost, verify_embedded_environment
from nahida_bot.core.instance_lock import (
    InstanceAlreadyRunningError,
    acquire_instance_lock,
    lock_path_for_db,
)
from nahida_bot.core.runtime_launcher import (
    REPO_ROOT,
    build_bootstrap_args,
    build_runtime_env,
    probe_runtime_binary,
    resolve_runtime_binary,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_minimal_config(
    tmp_path: Path,
    port: int,
    *,
    default_provider: str | None = "test-openai",
    runner_backend: str = "rust",
) -> tuple[Path, Path]:
    cfg: dict[str, Any] = {
        "app_name": "Nahida M3 Test",
        "log_level": "WARNING",
        "db_path": str(tmp_path / "nahida.db"),
        "workspace_base_dir": str(tmp_path / "workspace"),
        "exec_venv_path": "",
        "plugin_paths": [],
        "discover_builtin_channels": False,
        "execution": {
            "runner_backend": runner_backend,
            "supervisor_backend": "python",
            "min_available_memory_mb": 0,
            "max_concurrency": 1,
        },
        "webapi": {
            "enabled": True,
            "host": "127.0.0.1",
            "port": port,
        },
        "webui": {
            "enabled": False,
        },
        "providers": {
            "test-openai": {
                "type": "openai-compatible",
                "api_key": "sk-test-m3-dummy",
                "base_url": "http://127.0.0.1:9/v1",
                "models": ["gpt-4o-mini"],
            }
        },
    }
    if default_provider is not None:
        cfg["default_provider"] = default_provider
    config_file = tmp_path / "config-m3.yaml"
    config_file.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    env_file = tmp_path / ".env.empty"
    env_file.write_text("", encoding="utf-8")
    return config_file, env_file


def _wait_for_health(
    port: int, proc: subprocess.Popen[str], *, timeout: float = 30.0
) -> dict[str, Any]:
    """Poll /api/health until the application is fully started.

    The gateway answers HTTP 200 with ``status="degraded"`` before
    ``Application.start()`` completes (see nahida_bot/gateway/routes/health.py),
    so readiness requires ``status == "ok"`` and ``started is True``.
    """
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/api/health"
    last_state = ""
    with httpx.Client(trust_env=False, timeout=1.0) as client:
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                stdout, stderr = proc.communicate(timeout=5)
                raise AssertionError(
                    f"nahida-runtime exited early with code {rc}\n"
                    f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
                )
            try:
                resp = client.get(url)
                try:
                    body = resp.json()
                except Exception:
                    body = {}
                if not isinstance(body, dict):
                    body = {}
                last_state = f"HTTP {resp.status_code}: {resp.text}"
                if (
                    resp.status_code == 200
                    and body.get("status") == "ok"
                    and body.get("started") is True
                ):
                    return body
            except Exception as exc:
                last_state = repr(exc)
            time.sleep(0.15)
    proc.kill()
    stdout, stderr = proc.communicate(timeout=5)
    raise AssertionError(
        f"Timed out waiting for {url} to report status=ok/started=true "
        f"({last_state})\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )


def _send_graceful_interrupt(proc: subprocess.Popen[str]) -> None:
    if sys.platform == "win32":
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        proc.send_signal(signal.SIGINT)


def _spawn_runtime(binary: Path, start_args: list[str]) -> subprocess.Popen[str]:
    cmd = [
        str(binary),
        "start",
        *build_bootstrap_args(repo_root=REPO_ROOT),
        *start_args,
    ]
    kwargs: dict[str, Any] = {
        "env": build_runtime_env(),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(cmd, **kwargs)


def _drain_to_exit(
    proc: subprocess.Popen[str], *, timeout: float = 20.0
) -> tuple[str, str]:
    """``communicate()`` that never leaks the process on timeout."""
    try:
        return proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate(timeout=5)
        raise AssertionError(
            f"process did not exit within {timeout}s and was killed\n"
            f"STDOUT:\n{out}\nSTDERR:\n{err}"
        ) from None


def _terminate_runtime(proc: subprocess.Popen[str]) -> None:
    """Best-effort teardown so a failed test never leaves a runtime behind."""
    if proc.poll() is not None:
        return
    try:
        _send_graceful_interrupt(proc)
        proc.wait(timeout=10)
    except Exception:
        pass
    if proc.poll() is None:
        proc.kill()
    try:
        proc.communicate(timeout=5)
    except Exception:
        pass


@contextmanager
def _booted_runtime(
    binary: Path, common_args: list[str], port: int
) -> Iterator[subprocess.Popen[str]]:
    """Spawn the runtime, wait for full startup, and guarantee teardown."""
    proc = _spawn_runtime(binary, common_args)
    try:
        _wait_for_health(port, proc)
        yield proc
    finally:
        _terminate_runtime(proc)


# ── Instance lock unit & cross-process tests ──────────────────────────────────


def test_instance_lock_blocks_second_holder_until_released(tmp_path: Path) -> None:
    db = tmp_path / "nahida.db"
    lock1 = acquire_instance_lock(db, host_mode="python")
    assert lock1.lock_path == lock_path_for_db(db)

    with pytest.raises(InstanceAlreadyRunningError):
        acquire_instance_lock(db, host_mode="python")

    lock1.release()
    with acquire_instance_lock(db, host_mode="python") as lock2:
        assert lock2.lock_path.exists()


def test_instance_lock_cross_process_and_auto_release_on_kill(tmp_path: Path) -> None:
    import psutil

    db = tmp_path / "nahida.db"
    ready_file = tmp_path / "ready"
    script = (
        "import os, time\n"
        "from pathlib import Path\n"
        "from nahida_bot.core.instance_lock import acquire_instance_lock\n"
        f"lock = acquire_instance_lock({str(db)!r}, host_mode='python')\n"
        f"Path({str(ready_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", script])
    holder_pid: int | None = None
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            assert child.poll() is None
            time.sleep(0.05)
        assert ready_file.exists()
        holder_pid = int(ready_file.read_text(encoding="utf-8").strip())

        with pytest.raises(InstanceAlreadyRunningError):
            acquire_instance_lock(db, host_mode="python")
    finally:
        # On Windows, venv Scripts/python.exe is a launcher shim that spawns the
        # real CPython child process; kill the actual lock-holding process too.
        if holder_pid is not None and holder_pid != child.pid:
            try:
                real_proc = psutil.Process(holder_pid)
                real_proc.kill()
                real_proc.wait(timeout=5)
            except psutil.NoSuchProcess:
                pass
        child.kill()
        child.wait(timeout=5)

    # OS must release the lock immediately after abrupt termination.
    with acquire_instance_lock(db, host_mode="python"):
        pass


# ── Embedded host environment guard unit tests ────────────────────────────────


def test_verify_embedded_environment_rejects_disk_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_mod = types.SimpleNamespace(
        __file__="/tmp/nahida_exec_native.pyd",
        BUILTIN_EMBEDDED=True,
        API_VERSION=1,
    )
    monkeypatch.setattr(
        "nahida_bot.core.embedded_host.importlib.import_module",
        lambda name: fake_mod,
    )
    with pytest.raises(RuntimeError, match="disk extension"):
        verify_embedded_environment(sys.executable)


def test_verify_embedded_environment_rejects_runtime_as_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_mod = types.SimpleNamespace(
        __file__=None,
        BUILTIN_EMBEDDED=True,
        API_VERSION=1,
    )
    monkeypatch.setattr(
        "nahida_bot.core.embedded_host.importlib.import_module",
        lambda name: fake_mod,
    )
    monkeypatch.setattr(sys, "executable", "/opt/bin/nahida-runtime.exe")
    with pytest.raises(RuntimeError, match="nahida-runtime"):
        verify_embedded_environment()


@pytest.mark.asyncio
async def test_embedded_host_stop_is_idempotent_without_app() -> None:
    host = EmbeddedHost()
    await host.stop_application()
    await host.drain_remaining_tasks()


# ── CLI integration tests ─────────────────────────────────────────────────────


def test_cli_start_rust_delegates_without_instantiating_python_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / "nahida-runtime.exe"
    fake_bin.write_bytes(b"fake")
    captured: dict[str, Any] = {}

    def _fake_launch(binary: Path, start_args: list[str], **_kwargs: Any) -> int:
        captured["binary"] = binary
        captured["args"] = start_args
        return 0

    def _forbid_app(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "Python CLI must not instantiate Application under --runtime rust"
        )

    monkeypatch.setattr("nahida_bot.cli.launch_rust_runtime", _fake_launch)
    monkeypatch.setattr("nahida_bot.cli.Application", _forbid_app)

    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        [
            "start",
            "--runtime",
            "rust",
            "--runtime-path",
            str(fake_bin),
            "--config-yaml",
            "config-run.yaml",
            "--debug",
            "--skip-preflight",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["binary"] == fake_bin
    assert captured["args"] == [
        "--config-yaml",
        "config-run.yaml",
        "--debug",
        "--skip-preflight",
    ]


def test_cli_start_invalid_runtime_exits_2() -> None:
    runner = CliRunner()
    result = runner.invoke(cli_app, ["start", "--runtime", "bogus"])
    assert result.exit_code == 2


def test_cli_start_python_blocks_when_instance_lock_is_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path, env_path = _write_minimal_config(tmp_path, _free_port())
    db_path = tmp_path / "nahida.db"

    def _forbid_app(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Application must not start when instance lock is held")

    monkeypatch.setattr("nahida_bot.cli.Application", _forbid_app)

    with acquire_instance_lock(db_path, host_mode="rust-embedded"):
        runner = CliRunner()
        result = runner.invoke(
            cli_app,
            [
                "start",
                "--runtime",
                "python",
                "--config-yaml",
                str(cfg_path),
                "--env",
                str(env_path),
                "--skip-preflight",
            ],
        )
    assert result.exit_code == 3, result.output


# ── Real M3 `nahida-runtime` end-to-end tests ─────────────────────────────────


def _require_m3_binary() -> Path:
    env_path = os.environ.get("NAHIDA_RUNTIME_PATH", "").strip()
    binary = resolve_runtime_binary(repo_root=REPO_ROOT)
    if binary is None:
        if env_path:
            pytest.fail(
                f"NAHIDA_RUNTIME_PATH={env_path!r} is set explicitly but does "
                "not point to an existing nahida-runtime binary; refusing to "
                "skip silently."
            )
        pytest.skip(
            "nahida-runtime binary not built; run "
            "`uv run --no-sync python scripts/build_m3_runtime.py`"
        )
    return binary


@pytest.fixture(scope="module")
def m3_binary() -> Path:
    return _require_m3_binary()


def test_m3_fixture_fails_fast_on_explicit_invalid_runtime_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "does-not-exist" / "nahida-runtime"
    monkeypatch.setenv("NAHIDA_RUNTIME_PATH", str(missing))
    with pytest.raises(pytest.fail.Exception, match="NAHIDA_RUNTIME_PATH"):
        _require_m3_binary()


def test_m3_runtime_self_check(m3_binary: Path) -> None:
    ok, detail, report = probe_runtime_binary(m3_binary, repo_root=REPO_ROOT)
    assert ok, detail
    assert report is not None
    assert report["schema"] == 1
    assert report["builtin_exec_native"] is True
    assert report["exec_native_api_version"] == 1
    assert Path(report["sys_executable"]).resolve() == Path(sys.executable).resolve()
    assert report["sqlite_vec_version"]


def test_m3_runtime_preflight_failure_exits_1(m3_binary: Path, tmp_path: Path) -> None:
    cfg_path, env_path = _write_minimal_config(
        tmp_path, _free_port(), default_provider="nonexistent-provider"
    )
    proc = _spawn_runtime(
        m3_binary, ["--config-yaml", str(cfg_path), "--env", str(env_path)]
    )
    stdout, stderr = _drain_to_exit(proc, timeout=20)
    assert proc.returncode == 1, f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    # Preflight fails before acquiring lock, so lock remains free.
    with acquire_instance_lock(tmp_path / "nahida.db", host_mode="python"):
        pass


def test_m3_runtime_full_lifecycle_lock_exclusion_and_restart(
    m3_binary: Path, tmp_path: Path
) -> None:
    port = _free_port()
    cfg_path, env_path = _write_minimal_config(tmp_path, port)
    db_path = tmp_path / "nahida.db"
    common_args = [
        "--config-yaml",
        str(cfg_path),
        "--env",
        str(env_path),
        "--skip-preflight",
    ]

    # Pass 1: Cold boot -> /api/health -> Rust/Python lock exclusion -> graceful stop.
    with _booted_runtime(m3_binary, common_args, port) as proc1:
        # A second Rust instance on the same DB must immediately exit with code 3.
        dup_proc = _spawn_runtime(m3_binary, common_args)
        dup_out, dup_err = _drain_to_exit(dup_proc, timeout=20)
        assert dup_proc.returncode == 3, f"STDOUT:\n{dup_out}\nSTDERR:\n{dup_err}"

        # A Python instance attempting to acquire the same DB lock must also fail.
        with pytest.raises(InstanceAlreadyRunningError):
            acquire_instance_lock(db_path, host_mode="python")

        _send_graceful_interrupt(proc1)
        out1, err1 = _drain_to_exit(proc1, timeout=25)
        assert proc1.returncode == 0, f"STDOUT:\n{out1}\nSTDERR:\n{err1}"

    # Lock must be released cleanly after graceful stop.
    with acquire_instance_lock(db_path, host_mode="python"):
        pass

    # Pass 2: Clean restart on the exact same DB and port.
    with _booted_runtime(m3_binary, common_args, port) as proc2:
        _send_graceful_interrupt(proc2)
        out2, err2 = _drain_to_exit(proc2, timeout=25)
        assert proc2.returncode == 0, f"STDOUT:\n{out2}\nSTDERR:\n{err2}"


def test_m3_runtime_hard_kill_releases_lock_and_restart_takes_over(
    m3_binary: Path, tmp_path: Path
) -> None:
    port = _free_port()
    cfg_path, env_path = _write_minimal_config(tmp_path, port)
    db_path = tmp_path / "nahida.db"
    common_args = [
        "--config-yaml",
        str(cfg_path),
        "--env",
        str(env_path),
        "--skip-preflight",
    ]

    # Pass 1: boot a real Rust process, then hard-kill it (SIGKILL / TerminateProcess).
    with _booted_runtime(m3_binary, common_args, port) as proc1:
        proc1.kill()
        _drain_to_exit(proc1, timeout=5)

    # The OS must release the DB lock immediately after the abrupt kill; a
    # Python holder can acquire it even though the lock file itself survives.
    with acquire_instance_lock(db_path, host_mode="python"):
        pass

    # Pass 2: a fresh Rust runtime must take over the exact same DB and port.
    with _booted_runtime(m3_binary, common_args, port) as proc2:
        _send_graceful_interrupt(proc2)
        out2, err2 = _drain_to_exit(proc2, timeout=25)
        assert proc2.returncode == 0, f"STDOUT:\n{out2}\nSTDERR:\n{err2}"

    with acquire_instance_lock(db_path, host_mode="python"):
        pass


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM delivery is POSIX-only")
def test_m3_runtime_sigterm_exits_cleanly_and_releases_lock(
    m3_binary: Path, tmp_path: Path
) -> None:
    port = _free_port()
    cfg_path, env_path = _write_minimal_config(tmp_path, port)
    db_path = tmp_path / "nahida.db"
    common_args = [
        "--config-yaml",
        str(cfg_path),
        "--env",
        str(env_path),
        "--skip-preflight",
    ]
    with _booted_runtime(m3_binary, common_args, port) as proc:
        proc.send_signal(signal.SIGTERM)
        out, err = _drain_to_exit(proc, timeout=25)
        assert proc.returncode == 0, f"STDOUT:\n{out}\nSTDERR:\n{err}"

    # Lock must be released after the SIGTERM-driven shutdown.
    with acquire_instance_lock(db_path, host_mode="python"):
        pass


def test_m3_runtime_partial_startup_failure_cleans_up(
    m3_binary: Path, tmp_path: Path
) -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    occupied_port = int(blocker.getsockname()[1])
    cfg_path, env_path = _write_minimal_config(tmp_path, occupied_port)
    proc = _spawn_runtime(
        m3_binary,
        [
            "--config-yaml",
            str(cfg_path),
            "--env",
            str(env_path),
            "--skip-preflight",
        ],
    )
    try:
        stdout, stderr = _drain_to_exit(proc, timeout=30)
        assert proc.returncode == 1, f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    finally:
        blocker.close()

    # Instance lock must be released after partial startup cleanup.
    with acquire_instance_lock(tmp_path / "nahida.db", host_mode="python"):
        pass


def test_m3_runtime_blocked_by_python_instance_lock(
    m3_binary: Path, tmp_path: Path
) -> None:
    cfg_path, env_path = _write_minimal_config(tmp_path, _free_port())
    db_path = tmp_path / "nahida.db"
    with acquire_instance_lock(db_path, host_mode="python"):
        proc = _spawn_runtime(
            m3_binary,
            [
                "--config-yaml",
                str(cfg_path),
                "--env",
                str(env_path),
                "--skip-preflight",
            ],
        )
        stdout, stderr = _drain_to_exit(proc, timeout=20)
        assert proc.returncode == 3, f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"


def test_doctor_reports_m3_runtime_pass(
    m3_binary: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path, env_path = _write_minimal_config(tmp_path, _free_port())
    monkeypatch.setenv("NAHIDA_RUNTIME_PATH", str(m3_binary))
    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        [
            "doctor",
            "--runtime",
            "rust",
            "--config-yaml",
            str(cfg_path),
            "--env",
            str(env_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "nahida-runtime (M3)" in result.output
    m3_lines = [ln for ln in result.output.splitlines() if "nahida-runtime (M3)" in ln]
    assert m3_lines and "PASS" in m3_lines[0], result.output
