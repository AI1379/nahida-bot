"""Start the actual Python wheel and embedded hosts with one disposable DB."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
from contextlib import closing

import pytest

from tests.test_m3_runtime import _require_m3_binary
from tests.test_m4_runtime import boot
from tests.test_m5_catalog import require_m5

# Only this test adapter inspects the module marker. All business operations
# go through public SDK calls. No channel, provider or production config.
PROBE = """
import json, os, sys
from pathlib import Path
from nahida_bot_sdk import Plugin, register_command

class Probe(Plugin):
    @register_command("hi", aliases=["h"])
    async def hi(self, **kwargs):
        return "hi"

    async def on_load(self):
        self.api.register_page_handler("ops", self.action)

    async def on_enable(self):
        Path("mode.json").write_text(json.dumps({
            "embedded": bool(getattr(sys.modules.get("nahida_exec_native"),"BUILTIN_EMBEDDED",False)),
            "sdk": type(self.api).__name__, "pid":os.getpid()
        }))

    async def action(self, action, payload):
        if action=="put":
            created=await self.api.plugin_data_compare_and_set("once",None,payload)
            return {"created":created}
        return {"stored":await self.api.plugin_data_get("once"),
                "commands":sorted(cmd.name for cmd in self.api.list_commands())}
"""


def test_m5_live_hosts_publish_disable_reload_and_rollback(tmp_path):
    if os.environ.get("NAHIDA_REQUIRE_M5") != "1":
        pytest.skip("Explicit paired M5 artifacts required")
    require_m5()
    assert os.environ.get("NAHIDA_RUNTIME_PATH")
    binary = _require_m3_binary()
    path = tmp_path / "plugins" / "probe"
    path.mkdir(parents=True)
    (path / "plugin.yaml").write_text(
        'id: m5-probe\nname: Probe\nversion: "1.0.0"\nentrypoint: "m5probe:Probe"\n'
        "permissions: {plugin_data: {read: true, write: true}}\n"
        "contributes: {pages: [{id: ops, target: webui.admin, entry: ops.html}]}\n",
        encoding="utf8",
    )
    (path / "m5probe.py").write_text(PROBE, encoding="utf8")
    token = secrets.token_hex(24)
    marker = {"value": secrets.token_hex(16)}
    seen = []
    for embedded, backend in ((False, "rust"), (True, "rust"), (True, "python")):
        with boot(
            tmp_path,
            binary,
            embedded=embedded,
            backend="rust",
            token=token,
            plugin_backend=backend,
        ) as (client, process):

            def catalog():
                response = client.get("/api/plugin-catalog")
                assert (
                    response.status_code == 200
                    and response.headers["Cache-Control"] == "no-store"
                )
                return response.json()

            def action(action):
                result = client.post(
                    "/api/plugins/m5-probe/pages/ops/actions",
                    json={"action": action, "payload": marker},
                )
                assert result.status_code == 200, result.text
                return result.json()

            assert client.get(
                "/api/plugin-catalog", headers={"Authorization": ""}
            ).status_code in (401, 403)
            first = catalog()

            def generations():
                return {
                    p["id"]: p["generation"]
                    for p in client.get("/api/plugins").json()["plugins"]
                }

            original = generations()
            assert first["backend"] == backend and not first["restart_required"]
            plugins = {
                p["id"]: p["state"]
                for p in client.get("/api/plugins").json()["plugins"]
            }
            for owner in (
                "builtin-commands",
                "mcp",
                "knowledge_base",
                "m5-probe",
                "echo-plugin",
                "todo",
                "notification-router",
                "daily-brief",
            ):
                assert plugins[owner] == "enabled", plugins
            assert all(state != "error" for state in plugins.values())
            assert action("put") == {"created": not seen}
            state = action("state")
            assert state["stored"] == marker and {"ping", "hi"}.issubset(
                state["commands"]
            )
            seen.append(process.pid)
            assert (
                client.post("/api/plugins/echo-plugin/disable").json()["state"]
                == "disabled"
            )
            assert "ping" not in action("state")["commands"]
            off = catalog()
            assert (
                client.post("/api/plugins/echo-plugin/enable").json()["state"]
                == "enabled"
            )
            assert (
                client.post("/api/plugins/m5-probe/reload").json()["state"] == "enabled"
            )
            assert action("state") == state
            last = catalog()
            if backend == "rust":
                renewed = generations()
                assert renewed["echo-plugin"] > original["echo-plugin"]
                assert renewed["m5-probe"] > original["m5-probe"]
                assert renewed["todo"] == original["todo"]
                assert last["entries"] == first["entries"] == off["entries"] + 2
                assert last["active"] == first["active"] == off["active"] + 1
                assert last["version"] > off["version"] > first["version"]
                assert last["calls"] == last["preparing"] == 0
                assert marker["value"] not in json.dumps(last)
    from nahida_bot.db.engine import _SCHEMA_MIGRATIONS

    with closing(sqlite3.connect(tmp_path / "nahida.db")) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert db.execute("SELECT version FROM schema_version").fetchone() == (
            len(_SCHEMA_MIGRATIONS),
        )
        assert db.execute(
            "SELECT count(*) FROM plugin_data WHERE plugin_id='m5-probe'"
        ).fetchone() == (1,)


@pytest.mark.parametrize("mode", ["python", "rust"])
def test_doctor_checks_the_selected_catalog_artifact(tmp_path, monkeypatch, mode):
    if os.environ.get("NAHIDA_REQUIRE_M5") != "1":
        pytest.skip("M5 paired artifacts required")
    import yaml
    from typer.testing import CliRunner

    from nahida_bot.cli import app
    from tests.test_m3_runtime import _write_minimal_config

    monkeypatch.chdir(tmp_path)
    cfg, empty = _write_minimal_config(tmp_path, 6185, runner_backend="python")
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    data.update(
        agent_runtime={"coordination_backend": "rust", "plugin_backend": "rust"}
    )
    cfg.write_text(yaml.safe_dump(data), encoding="utf-8")
    result = CliRunner().invoke(
        app,
        ["doctor", "--config-yaml", str(cfg), "--env", str(empty), "--runtime", mode],
    )
    assert result.exit_code == 0, result.output
    assert "M5 plugin" in result.output
    assert ("built-in API v1" if mode == "rust" else "wheel API v1") in result.output
    assert not (tmp_path / "nahida.db").exists()
