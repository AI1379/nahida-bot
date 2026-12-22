"""Freeze v2 supervisor facts independently of the Rust implementation."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from nahida_bot.core import exec_worker
from nahida_bot.core.exec_runner import ExecRunner

_FIXTURE = Path(__file__).parent / "fixtures/runtime/exec_supervisor_v1.json"
CASES = json.loads(_FIXTURE.read_text(encoding="utf-8"))


def test_supervisor_request():
    request = CASES["request"]
    assert CASES["schema"] == 1
    wire = ExecRunner()._request(
        request["command"],
        timeout=request["timeout"],
        cwd=request["cwd"],
        env=request["env"],
    )
    assert wire.endswith(b"\n") and wire.count(b"\n") == 1
    assert json.loads(wire) == request


@pytest.mark.parametrize("sample", CASES["polls"])
def test_poll_precedence(monkeypatch, sample):
    monkeypatch.setattr(
        exec_worker, "time", SimpleNamespace(monotonic=lambda: sample["now"])
    )
    monkeypatch.setattr(
        exec_worker.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(available=sample["available"]),
    )
    reason = exec_worker.stop_reason(
        SimpleNamespace(finished=lambda: sample["finished"]),
        CASES["request"]["limits"],
        CASES["deadline"],
        SimpleNamespace(is_set=lambda: sample["disconnected"]),
        sample["rss"],
        sample["count"],
    )
    assert reason == sample["reason"]


@pytest.mark.parametrize("case", CASES["responses"])
def test_supervisor_reply(case):
    reply = case["reply"]
    result = ExecRunner._decode_response(json.dumps(reply))
    assert result.outcome.value == case["outcome"]
    assert list(result.cleanup_watch or []) == [
        tuple(identity) for identity in reply.get("cleanup_watch", [])
    ]


@pytest.mark.parametrize(
    "field", ["started", "cleanup_succeeded", "termination_reason"]
)
def test_missing_supervisor_evidence_is_not_success(field):
    reply = CASES["responses"][0]["reply"].copy()
    del reply[field]
    with pytest.raises(ValueError):
        ExecRunner._decode_response(json.dumps(reply))


def test_zero_exit_at_timeout_is_success_when_cleanup_is_confirmed():
    reply = CASES["responses"][0]["reply"] | {
        "termination_reason": "timeout",
        "returncode": 0,
        "cleanup_succeeded": True,
        "started": True,
    }
    result = ExecRunner._decode_response(json.dumps(reply))
    assert result.outcome.value == "succeeded"
    assert result.succeeded


@pytest.mark.parametrize(
    "change",
    [
        {"cleanup_watch": [[1042]]},
        {"cleanup_watch": [[0, 1700000001.0]]},
        {"cleanup_watch": [[1042, float("nan")]]},
        {"returncode": False},
        {"stdout": {}},
        {"queue_wait_seconds": 10},
    ],
)
def test_malformed_worker_reply_is_rejected(change):
    reply = CASES["responses"][0]["reply"] | change
    with pytest.raises(ValueError):
        ExecRunner._decode_response(json.dumps(reply))
