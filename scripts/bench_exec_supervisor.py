"""Compare the Python and Rust exec supervisors on synthetic commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import shlex
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]


def command_line(*argv: str) -> str:
    if sys.platform == "win32":
        return subprocess.list2cmdline(list(argv))
    return shlex.join(argv)


def request(command: str, timeout: float) -> dict[str, object]:
    return {
        "command": command,
        "timeout": timeout,
        "cwd": None,
        "env": None,
        "limits": {
            "memory_bytes": 512 * 1024 * 1024,
            "reserve_bytes": 0,
            "interval": 0.02,
            "output_bytes": 50_000,
            "max_processes": 64,
        },
    }


def percentile(samples: list[float], fraction: float) -> float:
    ordered = sorted(samples)
    index = max(0, math.ceil(len(ordered) * fraction) - 1)
    return ordered[index]


class PeakRss:
    """Measure the supervisor itself, excluding the command it owns.

    On Windows a venv python.exe is a small launcher that runs the real
    interpreter as a child, so the Python supervisor consists of both.
    """

    def __init__(self, pid: int, python_backend: bool) -> None:
        self.process = psutil.Process(pid)
        self.python_backend = python_backend
        self.peak = 0
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._sample, daemon=True)
        self.thread.start()

    def _sample(self) -> None:
        while not self.stop.is_set():
            try:
                total = self.process.memory_info().rss
                if self.python_backend:
                    for child in self.process.children(recursive=True):
                        try:
                            if "exec_worker.py" in " ".join(child.cmdline()):
                                total += child.memory_info().rss
                        except psutil.Error:
                            pass
                self.peak = max(self.peak, total)
            except psutil.Error:
                return
            self.stop.wait(0.005)

    def finish(self) -> int:
        self.stop.set()
        self.thread.join(timeout=1)
        return self.peak


async def spawn(executable: list[str]) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        *executable,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=0x08000000 if sys.platform == "win32" else 0,
        start_new_session=sys.platform != "win32",
    )


async def startup_call(
    executable: list[str], command: str, marker: Path, python_backend: bool
) -> tuple[float, int, dict[str, object]]:
    started = time.perf_counter()
    process = await spawn(executable)
    peak = PeakRss(process.pid, python_backend)
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write((json.dumps(request(command, 10.0)) + "\n").encode("utf-8"))
    await process.stdin.drain()
    async with asyncio.timeout(20):
        while not marker.exists():
            await asyncio.sleep(0.002)
    elapsed = (time.perf_counter() - started) * 1000
    reply = await asyncio.wait_for(process.stdout.readline(), 20)
    process.stdin.close()
    await process.wait()
    assert reply, "supervisor returned no reply"
    result = json.loads(reply)
    assert result["termination_reason"] == "completed"
    return elapsed, peak.finish(), result


async def timed_call(
    executable: list[str], command: str, timeout: float, python_backend: bool
) -> tuple[float, int, dict[str, object]]:
    started = time.perf_counter()
    process = await spawn(executable)
    peak = PeakRss(process.pid, python_backend)
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write((json.dumps(request(command, timeout)) + "\n").encode("utf-8"))
    await process.stdin.drain()
    reply = await asyncio.wait_for(process.stdout.readline(), 30)
    elapsed = (time.perf_counter() - started) * 1000
    process.stdin.close()
    await process.wait()
    result = json.loads(reply)
    return elapsed, peak.finish(), result


async def cancel_call(
    executable: list[str], command: str, marker: Path, python_backend: bool
) -> tuple[float, int, dict[str, object]]:
    process = await spawn(executable)
    peak = PeakRss(process.pid, python_backend)
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write((json.dumps(request(command, 30.0)) + "\n").encode("utf-8"))
    await process.stdin.drain()
    async with asyncio.timeout(10):
        while not marker.exists() or not marker.read_text().strip():
            await asyncio.sleep(0.005)
    child_pid = int(marker.read_text())
    started = time.perf_counter()
    process.stdin.close()
    reply = await asyncio.wait_for(process.stdout.readline(), 20)
    await process.wait()
    async with asyncio.timeout(10):
        while True:
            try:
                child = psutil.Process(child_pid)
                if not child.is_running() or child.status() == psutil.STATUS_ZOMBIE:
                    break
            except psutil.NoSuchProcess:
                break
            await asyncio.sleep(0.005)
    elapsed = (time.perf_counter() - started) * 1000
    result = json.loads(reply)
    return elapsed, peak.finish(), result


def summarize(values: list[float]) -> dict[str, float]:
    return {
        "median": round(statistics.median(values), 3),
        "p95": round(percentile(values, 0.95), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


async def measure(
    executable: list[str], iterations: int, python_backend: bool
) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="nahida-exec-bench-") as directory:
        tmp = Path(directory)
        sleeper = tmp / "sleep_worker.py"
        sleeper.write_text(
            "import time\nprint('synthetic')\ntime.sleep(0.3)\n", encoding="utf-8"
        )
        startup_worker = tmp / "startup_worker.py"
        startup_worker.write_text(
            "import sys\nopen(sys.argv[1],'w').write('started')\n", encoding="utf-8"
        )
        marker_worker = tmp / "cancel_worker.py"
        marker_worker.write_text(
            "import os,sys,time\n"
            "open(sys.argv[1],'w').write(str(os.getpid()))\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        sleeper_command = command_line(sys.executable, str(sleeper))
        start_marker = tmp / "start.marker"
        startup_command = command_line(
            sys.executable, str(startup_worker), str(start_marker)
        )
        marker = tmp / "cancel.pid"
        cancel_command = command_line(sys.executable, str(marker_worker), str(marker))

        await startup_call(executable, startup_command, start_marker, python_backend)
        start_marker.unlink(missing_ok=True)
        await timed_call(executable, sleeper_command, 10.0, python_backend)
        await cancel_call(executable, cancel_command, marker, python_backend)
        marker.unlink(missing_ok=True)

        startup: list[float] = []
        startup_rss: list[int] = []
        calls: list[float] = []
        call_rss: list[int] = []
        cancels: list[float] = []
        cancel_rss: list[int] = []
        for _ in range(iterations):
            start_marker.unlink(missing_ok=True)
            elapsed, rss, result = await startup_call(
                executable, startup_command, start_marker, python_backend
            )
            startup.append(elapsed)
            startup_rss.append(rss)
            elapsed, rss, result = await timed_call(
                executable, sleeper_command, 10.0, python_backend
            )
            assert result["termination_reason"] == "completed"
            calls.append(elapsed)
            call_rss.append(rss)
            elapsed, rss, result = await cancel_call(
                executable, cancel_command, marker, python_backend
            )
            assert result["termination_reason"] == "parent_disconnected"
            cancels.append(elapsed)
            cancel_rss.append(rss)
            marker.unlink(missing_ok=True)

    return {
        "startup_ms": summarize(startup),
        "call_roundtrip_ms": summarize(calls),
        "cancel_to_reclaim_ms": summarize(cancels),
        "supervisor_peak_rss_bytes": {
            "startup": max(startup_rss),
            "call_roundtrip": max(call_rss),
            "cancel_to_reclaim": max(cancel_rss),
        },
        "samples": {
            "startup_ms": [round(value, 3) for value in startup],
            "call_roundtrip_ms": [round(value, 3) for value in calls],
            "cancel_to_reclaim_ms": [round(value, 3) for value in cancels],
        },
    }


async def amain(arguments: argparse.Namespace) -> dict[str, object]:
    windows = sys.platform == "win32"
    name = "nahida-exec-supervisor.exe" if windows else "nahida-exec-supervisor"
    rust = (
        Path(arguments.rust_binary)
        if arguments.rust_binary
        else (ROOT / "runtime" / "target" / "release" / name)
    )
    if not rust.is_file():
        raise SystemExit(f"Rust supervisor not found: {rust}")
    backends = {
        "python": [
            sys.executable,
            "-E",
            "-s",
            str(ROOT / "nahida_bot" / "core" / "exec_worker.py"),
        ],
        "rust": [str(rust)],
    }
    report = {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "iterations": arguments.iterations,
        "backends": {},
    }
    for name, executable in backends.items():
        report["backends"][name] = await measure(
            executable, arguments.iterations, python_backend=name == "python"
        )
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--rust-binary", default="")
    parser.add_argument("--json-out", default="")
    arguments = parser.parse_args()
    if arguments.iterations < 1:
        parser.error("--iterations must be positive")
    report = asyncio.run(amain(arguments))
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if arguments.json_out:
        Path(arguments.json_out).write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
