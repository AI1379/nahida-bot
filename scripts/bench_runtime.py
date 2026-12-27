"""Isolated M3.5 benchmark: A/B/C/D entry/runner/supervisor combinations.

A python/python/python, B python/python/rust, C python/rust/rust (installed
wheel), D rust/builtin-rust/rust. Real app on throwaway temp SQLite/config/
plugin and loopback port; one fixed side-effect-free probe runs through
BotAPI.exec_runner after readiness; shutdown POST runs only after confirming
the port is this iteration's instance (app_name + token). Missing release
binaries/wheel fail with exit 2, no fallback/install. Child env is whitelisted
(no ENV_PATH/NAHIDA_CONFIG); logs are discarded; failures carry only short
error summaries. The fixed probe command is not a CLI option.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import secrets
import shlex
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from time import perf_counter

import httpx
import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nahida_bot.core.runtime_launcher import (  # noqa: E402
    build_bootstrap_args,
    build_runtime_env,
)

STAGE, EXPECTED_STDOUT, PROBE_NAME = "M3.5", "nahida-m3.5-bench-ok", "fixed_probe.py"
DEFAULT_ITERATIONS, WARMUP_RUNS = 5, 1
STARTUP_TIMEOUT, EXEC_TIMEOUT, RESULT_TIMEOUT, SHUTDOWN_TIMEOUT = 90.0, 15.0, 45.0, 30.0
METRICS = (
    "startup_ready_ms",
    "exec_roundtrip_ms",
    "shutdown_ms",
    "host_rss_bytes",
    "exec_peak_rss_bytes",
)
ENV_ALLOWLIST = set(
    "PATH HOME USER LANG LC_ALL TZ SystemRoot SYSTEMROOT WINDIR COMSPEC PATHEXT "
    "TEMP TMP TMPDIR USERPROFILE APPDATA LOCALAPPDATA HOMEDRIVE HOMEPATH OS".split()
)
CASES = {
    "A": (
        "Python entry / Python runner / Python supervisor",
        "python",
        "python",
        "python",
    ),
    "B": ("Python entry / Python runner / Rust supervisor", "python", "python", "rust"),
    "C": ("Python entry / Rust runner / Rust supervisor", "python", "rust", "rust"),
    "D": (
        "Rust entry / built-in Rust runner / Rust supervisor",
        "rust",
        "rust",
        "rust",
    ),
}


class SetupError(RuntimeError):
    """A selected case lacks its release binary or installed wheel."""


PROBE_SOURCE = '''"""Fixed offline probe for scripts/bench_runtime.py."""
import json, os
from pathlib import Path
cwd = Path.cwd()
receipt = {"nonce": (cwd / "nonce.txt").read_text(encoding="utf-8").strip(),
           "pid": os.getpid(), "cwd": str(cwd)}
(cwd / "probe_result.json").write_text(json.dumps(receipt), encoding="utf-8")
print("nahida-m3.5-bench-ok", flush=True)
'''

# Temporary workspace plugin. on_enable schedules a task which waits for the
# benchmark trigger, so startup and exec are measured separately. Its only
# command comes from the generated config; it never runs anything else.
PLUGIN_SOURCE = '''"""Temporary benchmark plugin (generated)."""
import asyncio, json, os, sys, time
from pathlib import Path
from nahida_bot_sdk import Plugin
KEYS = ("returncode", "stdout", "termination_reason", "truncated", "peak_rss_bytes",
        "error", "started", "cleanup_succeeded", "succeeded")

class BenchProbePlugin(Plugin):
    async def on_enable(self):
        self.probe_task = asyncio.create_task(self._run())

    async def _run(self):
        cfg = self.manifest.config
        native = sys.modules.get("nahida_exec_native")
        data = dict(python_pid=os.getpid(), native_file=getattr(native, "__file__", None),
                    native_builtin=bool(getattr(native, "BUILTIN_EMBEDDED", False)))
        try:
            runner = self.api.exec_runner
            data.update(requested_runner=runner.runner_backend, requested_supervisor=runner.supervisor_backend,
                        native_attached=runner._native is not None, unavailable=bool(runner._unavailable_error))
            deadline, trigger = time.monotonic() + 120.0, Path(cfg["trigger_path"])
            while not trigger.exists():
                if time.monotonic() >= deadline: raise TimeoutError("trigger missing")
                await asyncio.sleep(0.01)
            Path(cfg["nonce_path"]).write_text(str(cfg["nonce"]), encoding="utf-8")
            t = time.perf_counter()
            r = await runner.run(cfg["command"], timeout=float(cfg["timeout_seconds"]), cwd=cfg["cwd"], env=None)
            data["exec_ms"] = (time.perf_counter() - t) * 1000.0
            data["result"] = {k: getattr(r, k) for k in KEYS}
        except Exception as exc:
            data["error"] = type(exc).__name__
        Path(cfg["result_path"]).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
'''

MANIFEST_SOURCE = """id: bench-probe
name: M3.5 Benchmark Probe
version: "0.1.0"
entrypoint: bench_probe_plugin:BenchProbePlugin
enabled: true
permissions:
  system:
    subprocess: true
"""

CONFIG_TEMPLATE = """app_name: {app}
log_level: WARNING
db_path: nahida.db
workspace_base_dir: workspace
exec_venv_path: ""
plugin_paths: [plugins]
discover_builtin_channels: false
webui: {{enabled: false}}
processes: {{enabled: false}}
scheduler: {{memory_dreaming_enabled: false}}
execution: {{runner_backend: {runner}, supervisor_backend: {supervisor}, supervisor_path: {sup}, min_available_memory_mb: 0, max_concurrency: 1, check_interval_seconds: 0.02}}
webapi: {{enabled: true, host: 127.0.0.1, port: {port}, auth_token: {token}}}
bench-probe: {{enabled: true, command: {command}, cwd: ".", timeout_seconds: {timeout}, trigger_path: trigger.flag, nonce_path: nonce.txt, nonce: {nonce}, result_path: plugin_result.json}}
"""


def _launch(case_id, ctx, iter_dir, port, nonce):
    """Write throwaway config/plugin files for one iteration, then spawn."""
    _, entry, runner, supervisor = CASES[case_id]
    pdir = iter_dir / "plugins" / "bench-probe"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "bench_probe_plugin.py").write_text(PLUGIN_SOURCE, encoding="utf-8")
    (pdir / "plugin.yaml").write_text(MANIFEST_SOURCE, encoding="utf-8")
    (iter_dir / PROBE_NAME).write_text(PROBE_SOURCE, encoding="utf-8")
    j = json.dumps
    text = CONFIG_TEMPLATE.format(
        app=j(f"Nahida M3.5 Bench {nonce}"),
        runner=runner,
        supervisor=supervisor,
        sup=j(str(ctx["supervisor"] or "")),
        port=port,
        token=j(ctx["token"]),
        command=j(ctx["command"]),
        timeout=EXEC_TIMEOUT,
        nonce=j(nonce),
    )
    cfg_path, env_path = iter_dir / "config.yaml", iter_dir / "empty.env"
    cfg_path.write_text(text, encoding="utf-8")
    env_path.write_text("", encoding="utf-8")
    args = ["--config-yaml", str(cfg_path), "--env", str(env_path), "--skip-preflight"]
    cli = "from nahida_bot.cli import main; main()"
    if entry == "python":
        argv = [sys.executable, "-c", cli, "start", "--runtime", "python", *args]
        child_env = {**ctx["base_env"], "PYTHONPATH": str(ctx["repo_root"])}
    else:
        assert ctx["runtime"] is not None
        argv = [
            str(ctx["runtime"]),
            "start",
            *build_bootstrap_args(repo_root=ctx["repo_root"]),
            *args,
        ]
        child_env = build_runtime_env(ctx["base_env"])
        child_env.pop("PYTHONPATH", None)
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    shared_tmp = iter_dir.parent / "tmp"
    shared_tmp.mkdir(parents=True, exist_ok=True)
    child_env.update({key: str(shared_tmp) for key in ("TMPDIR", "TMP", "TEMP")})
    win = sys.platform == "win32"
    started = perf_counter()
    proc = subprocess.Popen(
        argv,
        cwd=str(iter_dir),
        env=child_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if win else 0,
        start_new_session=not win,
    )
    return proc, started


def _wait_health(proc, port, started, app_name):
    url = f"http://127.0.0.1:{port}/api/health"
    deadline = time.monotonic() + STARTUP_TIMEOUT
    with httpx.Client(trust_env=False, timeout=1.0) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"process exited with code {proc.returncode} before readiness"
                )
            try:
                response = client.get(url)
                body = response.json() if response.status_code == 200 else {}
                if isinstance(body, dict) and (
                    body.get("app_name"),
                    body.get("status"),
                    body.get("started"),
                ) == (app_name, "ok", True):
                    return (perf_counter() - started) * 1000.0
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.02)
    raise TimeoutError(f"not ready after {STARTUP_TIMEOUT:g}s")


def _stop(proc, port, token, app_name):
    base = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base, trust_env=False, timeout=5.0) as client:
            health = client.get("/api/health", timeout=2.0).json()
            if (
                proc.poll() is not None
                or not isinstance(health, dict)
                or health.get("app_name") != app_name
            ):
                raise RuntimeError("port is not this iteration's instance")
            started = perf_counter()
            response = client.post(
                "/api/system/actions/shutdown",
                json={"confirm": True, "reason": "m3.5-benchmark"},
                headers={"Authorization": f"Bearer {token}"},
            )
            if response.status_code != 200 or not response.json().get("accepted"):
                raise RuntimeError(f"shutdown rejected: HTTP {response.status_code}")
            proc.communicate(timeout=SHUTDOWN_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"shutdown timeout after {SHUTDOWN_TIMEOUT:g}s") from None
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"shutdown failed: {type(exc).__name__}") from exc
    return (perf_counter() - started) * 1000.0, proc.returncode


def _validate(case_id, host, payload, probe, nonce, iter_dir):
    _, entry, runner, supervisor = CASES[case_id]
    result = payload.get("result") or {}
    want_native = (
        "builtin" if entry == "rust" else ("disk" if runner == "rust" else "none")
    )
    native = (
        "builtin"
        if payload.get("native_builtin")
        else ("disk" if payload.get("native_file") else "none")
    )
    problems = []
    if payload.get("error"):
        problems.append(f"plugin error: {payload['error']}")
    binding = (
        host["host"] == ("rust-embedded" if entry == "rust" else "python")
        and (entry != "rust" or host["same_pid"])
        and payload.get("requested_runner") == runner
        and payload.get("requested_supervisor") == supervisor
        and not payload.get("unavailable")
        and bool(payload.get("native_attached")) == (runner == "rust")
        and native == want_native
    )
    if not binding:
        problems.append("binding mismatch")
    same_dir = Path(str(probe.get("cwd", ""))).resolve() == iter_dir.resolve()
    if (
        probe.get("nonce") != nonce
        or not isinstance(probe.get("pid"), int)
        or not same_dir
    ):
        problems.append(
            f"probe mismatch: nonce_ok={probe.get('nonce') == nonce}, cwd_ok={same_dir}"
        )
    ok = all(
        result.get(k) == v
        for k, v in (
            ("termination_reason", "completed"),
            ("returncode", 0),
            ("started", True),
            ("cleanup_succeeded", True),
            ("truncated", False),
            ("succeeded", True),
        )
    )
    if not ok or result.get("error"):
        problems.append("exec receipt mismatch")
    if str(result.get("stdout", "")).strip() != EXPECTED_STDOUT:
        problems.append("exec stdout mismatch")
    if not isinstance(payload.get("exec_ms"), (int, float)) or payload["exec_ms"] <= 0:
        problems.append("invalid exec_ms")
    return problems


def _run_once(case_id, ctx, iteration_dir):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    nonce = secrets.token_hex(8)
    app_name = f"Nahida M3.5 Bench {nonce}"
    proc = payload = probe = None
    host = host_rss = None
    exit_code = shutdown_ms = startup_ms = None
    stage = "spawn"
    errors = []
    try:
        proc, started = _launch(case_id, ctx, iteration_dir, port, nonce)
        stage = "startup"
        startup_ms = _wait_health(proc, port, started, app_name)
        stage = "exec"
        (iteration_dir / "trigger.flag").write_text("go", encoding="utf-8")
        deadline = time.monotonic() + RESULT_TIMEOUT
        result_file = iteration_dir / "plugin_result.json"
        while time.monotonic() < deadline and not isinstance(payload, dict):
            if result_file.is_file():
                try:
                    payload = json.loads(result_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    payload = None
            if payload is None and proc.poll() is not None:
                raise RuntimeError(
                    f"process exited with code {proc.returncode} before result"
                )
            time.sleep(0.01)
        if not isinstance(payload, dict):
            raise TimeoutError(f"plugin result missing after {RESULT_TIMEOUT:g}s")
        probe_file = iteration_dir / "probe_result.json"
        if not probe_file.is_file():
            raise RuntimeError("fixed probe wrote no probe_result.json")
        probe = json.loads(probe_file.read_text(encoding="utf-8"))
        root = psutil.Process(proc.pid)
        root_name = root.name().lower()
        is_runtime = ctx["runtime"] and Path(root.exe()).samefile(ctx["runtime"])
        host_rss = psutil.Process(payload["python_pid"]).memory_info().rss
        host = {
            "host": "rust-embedded"
            if is_runtime
            else "python"
            if root_name.startswith("python")
            else "unknown",
            "root": root_name,
            "same_pid": payload.get("python_pid") == proc.pid,
        }
        stage = "shutdown"
        shutdown_ms, exit_code = _stop(proc, port, ctx["token"], app_name)
        if exit_code != 0:
            errors.append(f"exit code {exit_code} after graceful shutdown")
        stage = "validate"
        errors.extend(_validate(case_id, host, payload, probe, nonce, iteration_dir))
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    finally:
        if proc is not None and proc.poll() is None:
            try:
                root = psutil.Process(proc.pid)
                for child in reversed(root.children(recursive=True)):
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        continue
            except psutil.Error as exc:
                errors.append(f"process tree cleanup: {type(exc).__name__}")
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5.0)
    if errors or host is None or host_rss is None:
        return None, {
            "stage": stage,
            "error": "; ".join(errors) or "missing host sample",
            "exit_code": proc.returncode if proc is not None else None,
        }
    assert proc is not None and payload is not None and probe is not None
    assert startup_ms is not None and shutdown_ms is not None and exit_code is not None
    result = payload.get("result") or {}
    return {
        "startup_ready_ms": round(startup_ms, 3),
        "exec_roundtrip_ms": round(float(payload["exec_ms"]), 3),
        "shutdown_ms": round(shutdown_ms, 3),
        "host_rss_bytes": int(host_rss),
        "exec_peak_rss_bytes": int(result.get("peak_rss_bytes") or 0),
        "bindings": {
            "host": host["host"],
            "root_process": host["root"],
            "runner": payload.get("requested_runner"),
            "supervisor": payload.get("requested_supervisor"),
            "native_module": "builtin"
            if payload.get("native_builtin")
            else ("disk" if payload.get("native_file") else "not_loaded"),
        },
    }, None


def run_benchmark(case_ids, *, iterations=DEFAULT_ITERATIONS, repo_root=ROOT, env=None):
    """Run the selected cases and return the aggregated JSON report."""
    if sys.platform not in {"win32", "linux"}:
        raise SetupError(f"M3.5 supports only Windows and Linux, not {sys.platform}")

    def stats(values):
        o = sorted(float(value) for value in values)
        return {
            "p50": round(statistics.median(o), 3),
            "p95": round(o[min(len(o) - 1, (len(o) * 95 + 99) // 100 - 1)], 3),
            "n": len(o),
        }

    source_env = dict(os.environ if env is None else env)
    try:
        spec = importlib.util.find_spec("nahida_exec_native")
        native_origin = spec.origin if spec is not None else None
    except (ImportError, ValueError):
        native_origin = None
    suffix = ".exe" if sys.platform == "win32" else ""
    base = Path(repo_root)
    rt = base / "runtime"
    runtime = Path(
        source_env.get("NAHIDA_RUNTIME_PATH", "").strip()
        or rt / f"nahida-runtime/target/release/nahida-runtime{suffix}"
    ).absolute()
    supervisor = Path(
        source_env.get("NAHIDA_SUPERVISOR_PATH", "").strip()
        or rt / f"target/release/nahida-exec-supervisor{suffix}"
    ).absolute()
    missing = []
    if any(CASES[c][1] == "rust" for c in case_ids) and not runtime.is_file():
        missing.append(f"runtime {runtime} (set NAHIDA_RUNTIME_PATH)")
    if any(CASES[c][3] == "rust" for c in case_ids) and not supervisor.is_file():
        missing.append(f"supervisor {supervisor} (set NAHIDA_SUPERVISOR_PATH)")
    if any(CASES[c][1] == "python" and CASES[c][2] == "rust" for c in case_ids) and (
        native_origin is None
    ):
        missing.append("installed M2a wheel (case C)")
    if missing:
        raise SetupError(
            "Missing artifact(s): "
            + "; ".join(missing)
            + ". Refusing fallback; build releases with scripts/build_m3_runtime.py "
            "--release --with-supervisor and install the wheel with "
            "scripts/build_exec_runtime.py --install."
        )
    runtime = runtime if any(CASES[c][1] == "rust" for c in case_ids) else None
    supervisor = supervisor if any(CASES[c][3] == "rust" for c in case_ids) else None
    body_env = {k: source_env[k] for k in ENV_ALLOWLIST if k in source_env}
    ctx = {
        "runtime": runtime,
        "supervisor": supervisor,
        "command": "",
        "token": secrets.token_urlsafe(24),
        "base_env": body_env,
        "repo_root": repo_root,
    }
    results = {}
    with tempfile.TemporaryDirectory(prefix="nahida-m3.5-bench-") as name:
        tmp = Path(name)
        argv = [sys.executable, PROBE_NAME]
        ctx["command"] = (
            subprocess.list2cmdline(argv)
            if sys.platform == "win32"
            else shlex.join(argv)
        )
        for case_id in case_ids:
            samples = []
            failures = []
            for index in range(WARMUP_RUNS + iterations):
                warm = index < WARMUP_RUNS
                label = (
                    "warmup-1" if warm else f"measured-{index - WARMUP_RUNS + 1:02d}"
                )
                sample, failure = _run_once(
                    case_id, ctx, tmp / f"iter-{case_id}-{label}"
                )
                if failure is not None:
                    failure["iteration"] = label
                    failures.append(failure)
                elif not warm:
                    assert sample is not None
                    samples.append(sample)
            measured_failed = sum(
                not str(f["iteration"]).startswith("warmup-") for f in failures
            )
            warmup_failed = len(failures) - measured_failed
            results[case_id] = {
                "iterations": {
                    "warmup": WARMUP_RUNS,
                    "requested": iterations,
                    "completed": len(samples),
                    "failed": measured_failed,
                    "skipped": 0,
                },
                "warmup_failed": warmup_failed,
                "bindings": samples[-1]["bindings"] if samples else None,
                "failures": failures,
                "summary": {
                    key: stats([s[key] for s in samples]) if samples else None
                    for key in METRICS
                },
            }
    completed = [
        c
        for c, r in results.items()
        if r["iterations"]["completed"] == iterations and not r["failures"]
    ]
    failed_runs = sum(result["iterations"]["failed"] for result in results.values())
    warmup_failures = sum(result["warmup_failed"] for result in results.values())
    skipped_runs = sum(result["iterations"]["skipped"] for result in results.values())

    def git(*args):
        try:
            return subprocess.check_output(
                ["git", "-C", str(repo_root), *args],
                text=True,
                timeout=10,
                stderr=subprocess.DEVNULL,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            return None

    revision = git("rev-parse", "HEAD")
    dirty = git("status", "--porcelain", "--untracked-files=normal")
    return {
        "schema": 1,
        "stage": STAGE,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ok": len(completed) == len(case_ids) and failed_runs == warmup_failures == 0,
        "platform": {"os": sys.platform, "python": sys.version.split()[0]},
        "git": {
            "revision": revision,
            "dirty": bool(dirty) if dirty is not None else None,
        },
        "invocation": {
            "cases": case_ids,
            "iterations_per_case": iterations,
            "warmup_runs_excluded": WARMUP_RUNS * len(case_ids),
        },
        "artifacts": {
            "runtime_binary": str(runtime) if runtime else None,
            "supervisor_binary": str(supervisor) if supervisor else None,
            "python_entry_native": native_origin,
            "probe_sha256": hashlib.sha256(PROBE_SOURCE.encode()).hexdigest(),
        },
        "methodology": (
            "startup=Popen->health ok+started matching app_name; exec=plugin perf_counter around exec_runner.run; "
            "shutdown=verified-instance POST->exit; host_rss_bytes=host process RSS after exec; "
            "exec_peak_rss_bytes=supervisor-reported command peak; median/nearest-rank P95, warmup excluded; "
            "temp-only data; whitelisted env; logs discarded"
        ),
        "cases": results,
        "summary": {
            "selected_cases": case_ids,
            "completed_cases": completed,
            "failed_runs": failed_runs,
            "skipped_runs": skipped_runs,
            "warmup_failures": warmup_failures,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline M3.5 benchmark (A/B/C/D).")
    parser.add_argument("--cases", default="A,B,C,D", help="Subset of A,B,C,D")
    parser.add_argument(
        "--iterations", type=int, default=DEFAULT_ITERATIONS, help="Iterations per case"
    )
    args = parser.parse_args(argv)
    if args.iterations < 1:
        parser.error("--iterations must be positive")
    requested = [part.strip().upper() for part in args.cases.split(",") if part.strip()]
    unknown = [c for c in requested if c not in CASES]
    if not requested or unknown:
        parser.error("--cases must be a comma-separated subset of A,B,C,D")
    case_ids = [c for c in CASES if c in set(requested)]
    try:
        report = run_benchmark(case_ids, iterations=args.iterations)
    except SetupError as exc:
        print(f"bench_runtime: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
