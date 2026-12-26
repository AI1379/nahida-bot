"""Cross-entrypoint checks that exercise the actual M3 release where available."""

from __future__ import annotations

from importlib.util import find_spec
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from nahida_bot.cli import app
from nahida_bot.core import embedded_host
from nahida_bot.core.instance_lock import acquire_instance_lock, lock_path_for_db
from nahida_bot.core.runtime_launcher import (
    REPO_ROOT,
    resolve_runtime_binary,
    runtime_binary_name,
)
from tests.test_m3_runtime import (
    _drain_to_exit,
    _free_port,
    _require_m3_binary,
    _send_graceful_interrupt,
    _spawn_runtime,
    _terminate_runtime,
    _wait_for_health,
    _write_minimal_config,
)


def test_runtime_path_is_not_searched_again_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    binary = tmp_path / "local-host"
    binary.touch()
    assert resolve_runtime_binary(binary.name) == binary


def test_launcher_follows_isolated_cargo_build_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NAHIDA_RUNTIME_PATH", raising=False)
    monkeypatch.setenv("CARGO_TARGET_DIR", "isolated")
    binary = tmp_path / "isolated" / "release" / runtime_binary_name()
    binary.parent.mkdir(parents=True)
    binary.touch()
    assert resolve_runtime_binary(repo_root=tmp_path) == binary


def test_doctor_requires_only_the_selected_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NAHIDA_RUNTIME_PATH", str(tmp_path / "missing"))
    monkeypatch.setenv("NAHIDA_RUNTIME_BACKEND", "rust")
    runner = CliRunner()
    missing = runner.invoke(app, ["doctor"])
    assert missing.exit_code == 1, missing.output
    assert "nahida-runtime (M3)" in missing.output
    fallback = runner.invoke(app, ["doctor", "--runtime", "python"])
    assert fallback.exit_code == 0, fallback.output


def test_python_rollback_still_requires_wheel_for_native_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "nahida_exec_native", None)
    monkeypatch.setenv("NAHIDA_RUNTIME_PATH", str(tmp_path / "missing"))
    cfg, env = _write_minimal_config(tmp_path, _free_port())
    result = CliRunner().invoke(
        app, ["doctor", "--runtime", "python", "-c", str(cfg), "--env", str(env)]
    )
    assert result.exit_code == 1, result.output
    assert "nahida_exec_native" in result.output


def test_embedded_host_rejects_mismatched_subprocess_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = SimpleNamespace(BUILTIN_EMBEDDED=True, API_VERSION=1)
    monkeypatch.setitem(sys.modules, "nahida_exec_native", native)
    monkeypatch.setattr(
        subprocess, "run", lambda *_a, **_kw: SimpleNamespace(stdout="(2, 7, 18)\n")
    )
    with pytest.raises(RuntimeError, match="subprocess Python"):
        embedded_host.verify_embedded_environment(sys.executable)


def test_application_constructor_failure_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, env = _write_minimal_config(tmp_path, _free_port())

    def fail(**_kwargs: object) -> None:
        raise RuntimeError("constructor failed")

    monkeypatch.setattr("nahida_bot.cli.Application", fail)
    result = CliRunner().invoke(
        app, ["start", "--runtime", "python", "-c", str(cfg), "--env", str(env)]
    )
    assert isinstance(result.exception, RuntimeError)
    assert str(result.exception) == "constructor failed"
    # The exception still owns the traceback; do not rely on __del__ to unlock.
    with acquire_instance_lock(tmp_path / "nahida.db"):
        pass


@pytest.mark.skipif(sys.platform != "linux", reason="Linux execve service handoff")
def test_linux_cli_preserves_pid_and_can_switch_back_to_python(tmp_path: Path) -> None:
    binary = _require_m3_binary()
    port = _free_port()
    # Run the same config under both hosts, including the native runner if
    # a matching M2a wheel is present in this environment.
    runner = "rust" if find_spec("nahida_exec_native") else "python"
    cfg, env = _write_minimal_config(tmp_path, port, runner_backend=runner)
    db = tmp_path / "nahida.db"
    for runtime, owner in (("rust", "rust-embedded"), ("python", "python")):
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from nahida_bot.cli import main; main()",
                "start",
                "--runtime",
                runtime,
                "--config-yaml",
                str(cfg),
                "--env",
                str(env),
            ],
            env={**os.environ, "NAHIDA_RUNTIME_PATH": str(binary)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            _wait_for_health(port, proc)
            holder = json.loads(lock_path_for_db(db).read_text(encoding="utf-8"))
            assert holder["host"] == owner
            assert holder["pid"] == proc.pid
            proc.terminate()  # only the CLI PID, not its process group
            out, err = _drain_to_exit(proc, timeout=25)
            assert proc.returncode == 0, (out, err)
        finally:
            # A regression to Popen would otherwise leave an orphaned service.
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate(timeout=5)
        with acquire_instance_lock(db):
            pass


@pytest.mark.parametrize("stall_stop", [False, True], ids=["cancel", "deadline"])
def test_signal_during_startup_waits_for_cleanup(
    tmp_path: Path, stall_stop: bool
) -> None:
    """Inject a stalled start without opening any channels or using a real DB."""
    binary = _require_m3_binary()
    cfg, env = _write_minimal_config(tmp_path, _free_port())
    # Overlay only the application callbacks; the production EmbeddedHost,
    # Tokio bridge, lock, Python cancellation and event loop are unchanged.
    package = tmp_path / "nahida_bot"
    package.mkdir()
    (package / "__init__.py").write_text(
        f"__path__.append({str(REPO_ROOT / 'nahida_bot')!r})\n"
        "import asyncio\n"
        "from pathlib import Path\n"
        "from nahida_bot.core.app import Application\n"
        f"root = Path({str(tmp_path)!r})\n"
        "async def start(self):\n"
        "    (root / 'starting').touch()\n"
        "    try:\n"
        "        await asyncio.Event().wait()\n"
        "    finally:\n"
        "        await asyncio.sleep(0)\n"
        "        (root / 'cancelled').touch()\n"
        "async def stop(self, **kwargs):\n"
        "    assert (root / 'cancelled').exists()\n"
        "    (root / 'stopping').touch()\n"
        f"    if {stall_stop}: await asyncio.Event().wait()\n"
        "Application.start = start\n"
        "Application.stop = stop\n",
        encoding="utf-8",
    )
    proc = _spawn_runtime(
        binary,
        [
            "--repo-root",
            str(tmp_path),
            "--site-packages",
            str(REPO_ROOT / "nahida-bot-sdk"),
            "--config-yaml",
            str(cfg),
            "--env",
            str(env),
            "--shutdown-timeout",
            "1" if stall_stop else "8",
        ],
    )
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "starting").exists():
            if proc.poll() is not None:
                pytest.fail(f"startup failed: {proc.communicate(timeout=5)}")
            assert time.monotonic() < deadline, "test application did not start"
            time.sleep(0.05)
        _send_graceful_interrupt(proc)
        out, err = _drain_to_exit(proc, timeout=12)
        assert (tmp_path / "stopping").exists(), (out, err)
        assert proc.returncode == (1 if stall_stop else 0), (out, err)
        if stall_stop:
            assert "shutdown exceeded" in err
    finally:
        _terminate_runtime(proc)
    with acquire_instance_lock(tmp_path / "nahida.db"):
        pass
