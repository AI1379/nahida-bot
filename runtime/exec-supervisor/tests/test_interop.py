"""Explicit two-toolchain check. Never replay a live bot request."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from nahida_bot.core.exec_runner import ExecRunner
from tests.test_exec_runner import script


async def test_real_python_worker_roundtrip(tmp_path):
    runner = ExecRunner(min_available_memory_mb=0, max_output_bytes=24)
    command = script(
        tmp_path,
        "import sys\n"
        "sys.stdout.buffer.write(b'{\"returncode\":0}\\n' + b'x' * 100)\n"
        "sys.stderr.buffer.write(b'diagnostic')\n"
        "sys.exit(7)\n",
    )
    with (
        patch.object(runner, "_request", wraps=runner._request) as encode,
        patch.object(
            runner, "_decode_response", wraps=runner._decode_response
        ) as decode,
    ):
        result = await runner.run(command, timeout=10.0, cwd=str(tmp_path), env=None)
    assert result.returncode == 7 and result.truncated
    assert result.started and result.cleanup_succeeded
    assert result.stderr == "diagnostic"
    assert result.stdout.startswith('{"returncode":0}\n')
    request = ExecRunner._request(
        runner, *encode.call_args.args, **encode.call_args.kwargs
    )
    raw = decode.call_args.args[0]
    replay = subprocess.run(
        ["cargo", "run", "--locked", "--quiet", "--example", "check_exchange"],
        cwd=Path(__file__).resolve().parents[1],
        input=request + raw.encode("utf-8"),
        capture_output=True,
        check=True,
        timeout=90,
    )
    echoed, reply = replay.stdout.splitlines()
    assert json.loads(echoed) == json.loads(request)
    assert ExecRunner._decode_response(
        reply.decode("utf-8")
    ) == ExecRunner._decode_response(raw)


@pytest.mark.skipif(
    sys.platform not in {"win32", "linux"},
    reason="Rust supervisor is validated on Windows and Linux",
)
async def test_real_rust_supervisor_binary_roundtrip(tmp_path):
    name = (
        "nahida-exec-supervisor.exe"
        if sys.platform == "win32"
        else "nahida-exec-supervisor"
    )
    default_target = Path(__file__).resolve().parents[2] / "target"
    target = Path(os.environ.get("CARGO_TARGET_DIR", default_target))
    binary = target.absolute() / "debug" / name
    if not binary.is_file():
        pytest.skip(
            "build the supervisor first: cargo build --manifest-path runtime/Cargo.toml"
        )
    runner = ExecRunner(
        supervisor_backend="rust",
        supervisor_path=str(binary),
        min_available_memory_mb=0,
        max_output_bytes=24,
    )
    result = await runner.run(
        script(
            tmp_path,
            "import sys\n"
            "sys.stdout.buffer.write(b'{\"returncode\":0}\\n' + b'x' * 100)\n"
            "sys.stderr.buffer.write(b'diagnostic')\n"
            "sys.exit(7)\n",
        ),
        timeout=10.0,
        cwd=str(tmp_path),
        env=None,
    )
    assert result.returncode == 7 and result.truncated
    assert result.started and result.cleanup_succeeded
    assert result.stderr == "diagnostic"
    assert result.stdout.startswith('{"returncode":0}\n')
