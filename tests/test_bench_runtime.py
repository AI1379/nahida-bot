"""Lightweight checks for the isolated M3.5 benchmark script.

The real four-way run is an acceptance step against release artifacts; these
tests avoid spawning the application and cover the fixed matrix, artifact
preflight, env isolation, source-binding validation and report aggregation.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import bench_runtime as bench


def _name(base: str) -> str:
    return f"{base}.exe" if sys.platform == "win32" else base


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"stub")


def _sample(value: float, bindings: dict | None = None) -> dict[str, Any]:
    return {
        **{key: value for key in bench.METRICS},
        "exit_code": 0,
        "bindings": bindings
        or {"host": "python", "runner": "python", "supervisor": "python"},
    }


def _attempt(case_id: str, tmp_path: Path) -> tuple[dict, dict, dict, Path]:
    _, entry, runner, supervisor = bench.CASES[case_id]
    native = "builtin" if entry == "rust" else ("disk" if runner == "rust" else "none")
    payload = {
        "python_pid": 4000,
        "native_file": "x.pyd" if native == "disk" else None,
        "native_builtin": native == "builtin",
        "requested_runner": runner,
        "requested_supervisor": supervisor,
        "native_attached": native != "none",
        "unavailable": None,
        "exec_ms": 12.5,
        "error": None,
        "result": {
            "returncode": 0,
            "stdout": bench.EXPECTED_STDOUT + "\n",
            "stderr": "",
            "termination_reason": "completed",
            "truncated": False,
            "peak_rss_bytes": 1234,
            "error": "",
            "started": True,
            "cleanup_succeeded": True,
            "succeeded": True,
        },
    }
    host = {
        "host": "rust-embedded" if entry == "rust" else "python",
        "root": "nahida-runtime.exe" if entry == "rust" else "python.exe",
        "same_pid": entry == "rust",
    }
    iter_dir = tmp_path / case_id
    iter_dir.mkdir(exist_ok=True)
    probe = {"nonce": "n1", "pid": 123, "cwd": str(iter_dir)}
    return host, payload, probe, iter_dir


def test_case_matrix_cli_and_fixed_command() -> None:
    assert list(bench.CASES) == ["A", "B", "C", "D"]
    assert [bench.CASES[c][1:] for c in "ABCD"] == [
        ("python", "python", "python"),
        ("python", "python", "rust"),
        ("python", "rust", "rust"),
        ("rust", "rust", "rust"),
    ]
    assert bench.EXPECTED_STDOUT in bench.PROBE_SOURCE
    for argv in (["--command", "echo custom"], ["--cases", "Z"], ["--iterations", "0"]):
        with pytest.raises(SystemExit) as excinfo:
            bench.main(argv)
        assert excinfo.value.code == 2


def test_validate_accepts_each_case_and_rejects_bad_bindings(tmp_path: Path) -> None:
    for case_id in "ABCD":
        host, payload, probe, iter_dir = _attempt(case_id, tmp_path)
        assert bench._validate(case_id, host, payload, probe, "n1", iter_dir) == []

    host, payload, probe, iter_dir = _attempt("C", tmp_path)
    payload.update(native_attached=False, native_file=None, unavailable="no module")
    assert bench._validate("C", host, payload, probe, "n1", iter_dir) == [
        "binding mismatch"
    ]

    host, payload, probe, iter_dir = _attempt("B", tmp_path)
    probe["nonce"] = "other"
    payload["result"]["stdout"] = "forged"
    errors = bench._validate("B", host, payload, probe, "n1", iter_dir)
    assert len(errors) == 2
    assert any("probe mismatch" in error for error in errors)
    assert "exec stdout mismatch" in errors

    host, payload, probe, iter_dir = _attempt("D", tmp_path)
    host["same_pid"] = False
    assert bench._validate("D", host, payload, probe, "n1", iter_dir) == [
        "binding mismatch"
    ]


def test_missing_release_wheel_fail_before_any_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _touch(repo / "runtime/nahida-runtime/target/debug" / _name("nahida-runtime"))
    _touch(repo / "runtime/target/debug" / _name("nahida-exec-supervisor"))
    monkeypatch.setattr(
        bench, "_run_once", lambda *a, **k: pytest.fail("must not spawn")
    )
    with pytest.raises(bench.SetupError, match="runtime"):
        bench.run_benchmark(["D"], iterations=1, repo_root=repo, env={})
    with pytest.raises(bench.SetupError, match="supervisor"):
        bench.run_benchmark(["B"], iterations=1, repo_root=repo, env={})
    _touch(repo / "runtime/target/release" / _name("nahida-exec-supervisor"))
    monkeypatch.setattr(bench.importlib.util, "find_spec", lambda _name: None)
    with pytest.raises(bench.SetupError, match="wheel"):
        bench.run_benchmark(["C"], iterations=1, repo_root=repo, env={})


def test_env_is_whitelisted_and_release_overrides_are_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, supervisor = tmp_path / "custom-runtime", tmp_path / "custom-supervisor"
    _touch(runtime)
    _touch(supervisor)
    captured: dict[str, dict] = {}

    def fake_run(case_id: str, ctx: dict, iteration_dir: Path):
        captured[case_id] = ctx
        return _sample(1.0), None

    monkeypatch.setattr(bench, "_run_once", fake_run)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "NAHIDA_RUNTIME_PATH": str(runtime),
        "NAHIDA_SUPERVISOR_PATH": str(supervisor),
        "NAHIDA_CONFIG": "real-config.yaml",
        "ENV_PATH": "real.env",
        "SECRET_TOKEN": "must-not-leak",
    }
    report = bench.run_benchmark(["D"], iterations=1, repo_root=tmp_path, env=env)
    assert report["ok"] is True
    assert report["artifacts"]["runtime_binary"] == str(runtime)
    assert report["artifacts"]["supervisor_binary"] == str(supervisor)
    child_env = captured["D"]["base_env"]
    assert child_env["PATH"] == env["PATH"]
    for forbidden in ("NAHIDA_CONFIG", "ENV_PATH", "SECRET_TOKEN"):
        assert forbidden not in child_env
    assert captured["D"]["runtime"] == runtime
    assert captured["D"]["supervisor"] == supervisor


def test_report_aggregates_measured_samples_and_excludes_warmup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor = tmp_path / "supervisor"
    _touch(supervisor)
    calls: list[str] = []

    def fake_run(case_id: str, ctx: dict, iteration_dir: Path):
        calls.append(iteration_dir.name)
        if "warmup" in iteration_dir.name:
            return None, {"stage": "startup", "error": "warmup failed", "exit_code": 1}
        if iteration_dir.name.endswith("measured-02"):
            return None, {"stage": "exec", "error": "measured failed", "exit_code": 1}
        value = 2.0 if iteration_dir.name.endswith("measured-01") else 3.0
        return _sample(value, {"host": "python", "supervisor": "rust"}), None

    monkeypatch.setattr(bench, "_run_once", fake_run)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "NAHIDA_SUPERVISOR_PATH": str(supervisor),
    }
    report = bench.run_benchmark(["B"], iterations=3, repo_root=tmp_path, env=env)

    assert report["ok"] is False
    result = report["cases"]["B"]
    assert result["iterations"] == {
        "warmup": 1,
        "requested": 3,
        "completed": 2,
        "failed": 1,
        "skipped": 0,
    }
    assert result["warmup_failed"] == 1
    assert [f["iteration"] for f in result["failures"]] == ["warmup-1", "measured-02"]
    assert result["failures"][1] == {
        "stage": "exec",
        "error": "measured failed",
        "exit_code": 1,
        "iteration": "measured-02",
    }
    assert result["summary"]["startup_ready_ms"] == {"p50": 2.5, "p95": 3.0, "n": 2}
    assert result["bindings"] == {"host": "python", "supervisor": "rust"}
    assert report["summary"]["failed_runs"] == 1
    assert report["summary"]["warmup_failures"] == 1
    assert report["invocation"]["warmup_runs_excluded"] == 1
    assert len(calls) == 4
