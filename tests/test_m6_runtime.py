"""Exercise the packaged loop and rollback with real SDK tools on a disposable DB."""

import json
import os
import secrets
import sqlite3
from contextlib import closing

import pytest
import yaml
from typer.testing import CliRunner

from nahida_bot.agent.control import require_agent_native
from nahida_bot.cli import app
from tests.test_m3_runtime import _require_m3_binary, _write_minimal_config
from tests.test_m4_runtime import boot


# Only this local fixture inspects the host. The tool travels through the SDK,
# actual plugin registry and durable receipt path. No external model or channel.
PROBE = """
import json, os, sys
from pathlib import Path
from nahida_bot_sdk import Plugin
from nahida_bot.agent.providers import ChatProvider, ProviderResponse, ToolCall
from unittest.mock import patch
from nahida_bot.agent.tokenization import CharacterEstimateTokenizer

class Model(ChatProvider):
    name = "offline"
    tokenizer = CharacterEstimateTokenizer()
    calls = 0
    async def _chat_impl(self, *, messages, **kw):
        self.calls += 1
        if self.calls == 1:
            return ProviderResponse("", [ToolCall("first", "m6_read", {})])
        if self.calls != 2 or messages[-1].role != "tool" or "fixture-result" not in messages[-1].content:
            return ProviderResponse("missing receipt")
        return ProviderResponse("done")

class Probe(Plugin):
    async def on_load(self):
        self.reads = 0
        self.api.register_tool("m6_read", "read", {"type":"object"}, self.read, parallel_safe=True)
        self.api.register_page_handler("ops", self.action)

    async def read(self):
        self.reads += 1
        return "fixture-result"

    async def on_enable(self):
        Path("mode.json").write_text(json.dumps({
            "embedded": bool(getattr(sys.modules.get("nahida_exec_native"),"BUILTIN_EMBEDDED",False)),
            "sdk": type(self.api).__name__, "pid":os.getpid()
        }))

    async def action(self, action, payload):
        app = self.api._host._event_bus.context.app
        model = Model()
        # Do not fetch a tokenizer vocabulary on an empty machine.
        with (patch.object(app.agent_loop.provider, "_chat_impl", model._chat_impl),
              patch("nahida_bot.agent.tokenization._o200k_encoding", return_value=None)):
            result = await app.session_runner.run(
                user_message="offline", system_prompt="offline", session_id="m6-probe",
                tool_allowlist={"m6_read"},
            )
        return {"model": model.calls, "tools": self.reads, "state": result.terminal_state,
                "steps": result.steps, "answer": result.final_response,
                "native": [app.agent_loop._native is not None,
                           app.scheduler_service._repo._native is not None,
                           app.orchestration_service._background is not None]}
"""


@pytest.fixture
def paired():
    if os.environ.get("NAHIDA_REQUIRE_M6") != "1":
        pytest.skip("Explicit paired M6 artifacts required")
    if not os.environ.get("NAHIDA_RUNTIME_PATH"):
        pytest.fail("Set NAHIDA_RUNTIME_PATH to the matching M6 host")
    require_agent_native()
    return _require_m3_binary()


def test_wheel_embedded_and_rollback_with_m4_m5(tmp_path, paired):
    path = tmp_path / "plugins" / "probe"
    path.mkdir(parents=True)
    (path / "plugin.yaml").write_text(
        'id: m6-probe\nname: Probe\nversion: "1.0.0"\nentrypoint: "m6probe:Probe"\n'
        "load_phase: post-agent\n"
        "contributes: {pages: [{id: ops, target: webui.admin, entry: ops.html}]}\n",
        encoding="utf8",
    )
    (path / "m6probe.py").write_text(PROBE, encoding="utf8")
    token = secrets.token_hex(24)
    for n, (embedded, backend) in enumerate(
        [(False, "rust"), (True, "rust"), (True, "python")], 1
    ):
        with boot(
            tmp_path,
            paired,
            embedded=embedded,
            backend="rust",
            token=token,
            plugin_backend="rust",
            loop_backend=backend,
        ) as (client, _):
            assert client.get("/api/coordination").json()["loop_backend"] == backend
            response = client.post(
                "/api/plugins/m6-probe/pages/ops/actions",
                json={"action": "run", "payload": {}},
            )
            assert response.status_code == 200, response.text
            assert response.json() == {
                "model": 2,
                "tools": 1,
                "state": "completed",
                "steps": 2,
                "answer": "done",
                "native": [backend == "rust"] * 3,
            }
        with closing(sqlite3.connect(tmp_path / "nahida.db")) as db:
            assert (
                db.execute("SELECT terminal_state FROM agent_runs").fetchall()
                == [("completed",)] * n
            )
            assert (
                db.execute(
                    "SELECT tool_name,call_id FROM agent_execution_receipts"
                ).fetchall()
                == [("m6_read", "first")] * n
            )
            rows = db.execute(
                "SELECT payload_json FROM agent_run_events WHERE event_type = 'terminal'"
            ).fetchall()
            assert [json.loads(row[0])["reason"] for row in rows] == [
                "tool_calls_completed"
            ] * n


@pytest.mark.parametrize("mode", ["python", "rust"])
def test_doctor_uses_selected_agent_artifact(tmp_path, paired, monkeypatch, mode):
    monkeypatch.chdir(tmp_path)
    cfg, empty = _write_minimal_config(tmp_path, 6186, runner_backend="python")
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    data.update(agent_runtime={"loop_backend": "rust"})
    cfg.write_text(yaml.safe_dump(data), encoding="utf-8")
    result = CliRunner().invoke(
        app,
        ["doctor", "--config-yaml", str(cfg), "--env", str(empty), "--runtime", mode],
    )
    assert result.exit_code == 0, result.output
    assert "M6 agent" in result.output
    assert ("built-in API v2" if mode == "rust" else "wheel API v2") in result.output
    assert not (tmp_path / "nahida.db").exists()
