"""Discovery, environment setup, offline self-check, and launch for M3 ``nahida-runtime``."""

from __future__ import annotations

import json
import os
import shutil
import site
import subprocess
import sys
import sysconfig
from collections.abc import Mapping
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]


def runtime_binary_name() -> str:
    return "nahida-runtime.exe" if sys.platform == "win32" else "nahida-runtime"


def resolve_runtime_binary(
    explicit_path: str | None = None,
    *,
    repo_root: Path | None = None,
) -> Path | None:
    """Locate the compiled ``nahida-runtime`` binary without guessing across platforms."""
    requested = explicit_path or os.environ.get("NAHIDA_RUNTIME_PATH", "").strip()
    if requested:
        # A bare relative filename must not be looked up again on PATH by Popen.
        candidate = Path(requested).absolute()
        return candidate if candidate.is_file() else None

    root = repo_root or REPO_ROOT
    name = runtime_binary_name()
    targets = [
        root / "runtime" / "nahida-runtime" / "target",
        root / "runtime" / "target",
    ]
    if target := os.environ.get("CARGO_TARGET_DIR"):
        # build_m3_runtime.py invokes Cargo from the repository root.
        targets = [root / target]
    for profile in ("release", "debug"):
        for directory in targets:
            candidate = directory / profile / name
            if candidate.is_file():
                return candidate

    found = shutil.which(name)
    return Path(found) if found else None


def build_runtime_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build environment variables so ``nahida-runtime`` locates the matching CPython library."""
    env = dict(os.environ if base_env is None else base_env)
    env["PYO3_PYTHON"] = sys.executable
    env["PYTHONHOME"] = sys.base_prefix
    if sys.platform == "win32":
        dll_dirs = [
            sys.base_prefix,
            str(Path(sys.base_prefix) / "DLLs"),
            str(Path(sys.executable).parent),
        ]
        existing = env.get("PATH", "")
        env["PATH"] = os.pathsep.join(dll_dirs + ([existing] if existing else []))
    else:
        libdir = sysconfig.get_config_var("LIBDIR")
        lib_dirs = [d for d in (libdir, str(Path(sys.base_prefix) / "lib")) if d]
        existing = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = os.pathsep.join(
            lib_dirs + ([existing] if existing else [])
        )
    return env


def build_bootstrap_args(*, repo_root: Path | None = None) -> list[str]:
    """Build explicit interpreter/path arguments for ``nahida-runtime``."""
    root = repo_root or REPO_ROOT
    args = [
        "--python-exe",
        sys.executable,
    ]
    if (root / "nahida_bot").is_dir():
        args.extend(["--repo-root", str(root)])
    seen: set[str] = set()
    for sp in site.getsitepackages():
        if Path(sp).is_dir() and sp not in seen:
            seen.add(sp)
            args.extend(["--site-packages", sp])
    return args


def probe_runtime_binary(
    binary: Path,
    *,
    repo_root: Path | None = None,
    timeout: float = 15.0,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Run ``nahida-runtime --self-check`` in an isolated subprocess."""
    expected_platform = {"win32": "windows", "linux": "linux"}.get(sys.platform)
    if expected_platform is None:
        return False, f"nahida-runtime is not validated on {sys.platform}", None

    cmd = [str(binary), "--self-check", *build_bootstrap_args(repo_root=repo_root)]
    try:
        completed = subprocess.run(
            cmd,
            env=build_runtime_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"self-check execution failed: {exc}", None

    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        return False, f"self-check exited {completed.returncode}: {detail}", None

    try:
        report = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        return False, f"self-check returned invalid JSON: {exc}", None

    if (
        not isinstance(report, dict)
        or report.get("schema") != 1
        or report.get("ok") is not True
        or report.get("platform") != expected_platform
        or report.get("builtin_exec_native") is not True
        or report.get("exec_native_api_version") != 1
        or report.get("python_version") != list(sys.version_info[:3])
        or report.get("sys_executable") != sys.executable
        or not report.get("sqlite_vec_version")
    ):
        return False, f"self-check returned invalid report: {report!r}", None

    py_ver = ".".join(str(x) for x in report.get("python_version", []))
    detail = (
        f"v{report.get('runtime_version', '?')} · Python {py_ver} · "
        f"built-in nahida_exec_native · {binary}"
    )
    return True, detail, report


def launch_rust_runtime(
    binary: Path,
    start_args: list[str],
    *,
    repo_root: Path | None = None,
) -> int:
    """Delegate process execution to ``nahida-runtime start`` and forward its exit code."""
    cmd = [
        str(binary),
        "start",
        *build_bootstrap_args(repo_root=repo_root),
        *start_args,
    ]
    env = build_runtime_env()
    if sys.platform == "linux":
        # systemd must reach Tokio even when signaling only the original CLI
        # PID. A waiting Python wrapper would orphan the host on SIGTERM.
        os.execve(binary, cmd, env)
    proc = subprocess.Popen(cmd, env=env)
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            # Let the child Rust runtime complete its own SIGINT drain/abort
            # sequence rather than tearing it down prematurely.
            continue
