"""Exercise wheel → embedded → Python rollback against one disposable DB."""

import json
import os
import secrets
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager

import httpx
import pytest
import yaml

from nahida_bot.core.runtime_launcher import (
    REPO_ROOT,
    build_bootstrap_args,
    build_runtime_env,
)
from nahida_bot.core.task_runtime.native_lane import require_native
from tests.test_m3_runtime import (
    _free_port,
    _require_m3_binary,
    _wait_for_health,
    _write_minimal_config,
)


# A trusted test-only adapter. It never loads an external transport or sends an
# LLM request. The platform's receive log is deliberately outside the Bot DB.
PROBE = """
import asyncio, json, os, sys
from pathlib import Path
from types import SimpleNamespace
from nahida_bot_sdk import Plugin
from nahida_bot.agent.loop import LoopEvent

class LocalAgent:
    async def run_stream(self, **kw):
        lane = self.runner.run_tracker._lanes["probe"]
        native = sys.modules.get("nahida_exec_native")
        Path("mode.json").write_text(json.dumps({
            "pid": os.getpid(), "lane": type(lane).__name__,
            "embedded": bool(getattr(native, "BUILTIN_EMBEDDED", False)),
        }))
        yield LoopEvent(type="done", final_response="synthetic", terminal_state="completed")

class Probe(Plugin):
    async def on_enable(self):
        app = self.api._event_bus.context.app
        app.channel_registry.register(SimpleNamespace(channel_id="probe", send_message=self.send))
        agent = LocalAgent()
        agent.runner = app.session_runner
        agent.runner.agent = agent
        await agent.runner.run(user_message="offline", session_id="probe", system_prompt="")

    async def send(self, target, message):
        with Path("receives").open("a", encoding="utf-8") as out:
            print(message.text, file=out)
        if message.text == "interrupted":
            await asyncio.Event().wait()
        return "receipt-1"
"""


@contextmanager
def boot(
    tmp_path,
    binary,
    *,
    embedded,
    backend,
    token,
    plugin_backend=None,
    loop_backend=None,
):
    port = _free_port()
    cfg, empty = _write_minimal_config(tmp_path, port, runner_backend="python")
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    data.update(
        plugin_paths=[str(tmp_path / "plugins")],
        agent_runtime={"coordination_backend": backend},
        processes={"enabled": False},
        scheduler={"memory_dreaming_enabled": False},
    )
    if loop_backend is not None:
        data["agent_runtime"].update(
            loop_backend=loop_backend, canonical_ledger_enabled=True
        )
    if plugin_backend is not None:
        data["agent_runtime"]["plugin_backend"] = plugin_backend
        data["plugin_paths"].append(str(REPO_ROOT / "plugins" / "echo"))
        data["todo"] = {"enabled": True}
        data["notification-router"] = {"enabled": True}
        data["daily-brief"] = {"enabled": True}
    data["webapi"]["auth_token"] = token
    cfg.write_text(yaml.safe_dump(data), encoding="utf-8")
    common = ["--config-yaml", str(cfg), "--env", str(empty)]
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "TMPDIR",
            "LANG",
            "COMSPEC",
            "PATHEXT",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
            "TIKTOKEN_CACHE_DIR",
        }
    }
    env.update(
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        HOME=str(tmp_path),
        VIRTUAL_ENV=sys.prefix,
    )
    if embedded:
        cmd = [
            str(binary),
            "start",
            *build_bootstrap_args(repo_root=REPO_ROOT),
            *common,
        ]
        env = build_runtime_env(env)
    else:
        env["PYTHONPATH"] = str(REPO_ROOT)
        cmd = [
            sys.executable,
            "-c",
            "from nahida_bot.cli import main;main()",
            "start",
            "--runtime",
            "python",
            *common,
        ]
    proc = subprocess.Popen(
        cmd,
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        _wait_for_health(port, proc, timeout=70)
        mode = json.loads((tmp_path / "mode.json").read_text())
        if plugin_backend is None:
            assert mode["lane"] == (
                "NativeSessionLane" if backend == "rust" else "SessionLane"
            )
        else:
            assert mode["sdk"] == (
                "NativeBotAPI" if plugin_backend == "rust" else "RealBotAPI"
            )
        assert mode["embedded"] is embedded
        if embedded:
            assert mode["pid"] == proc.pid
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Authorization": "Bearer " + token},
            trust_env=False,
            timeout=8,
        ) as client:
            assert client.get("/api/status").json()["app"]["pid"] == mode["pid"]
            status = client.get("/api/coordination")
            assert (
                status.status_code == 200
                and status.headers["Cache-Control"] == "no-store"
            )
            assert (
                status.json()["backend"] == backend
                and status.json()["durable_effects"] is True
            )
            assert status.json()["blocked_sessions"] == 0
            assert client.get(
                "/api/coordination", headers={"Authorization": ""}
            ).status_code in (401, 403)
            yield client, proc
            if proc.poll() is None:
                assert client.post(
                    "/api/system/actions/shutdown",
                    json={"confirm": True, "reason": "offline-m4"},
                ).json()["accepted"]
                output, _ = proc.communicate(timeout=35)
                assert proc.returncode == 0, output[-1500:]
    finally:
        if proc.poll() is None:
            import psutil

            try:
                for child in psutil.Process(proc.pid).children(recursive=True):
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
            finally:
                proc.kill()
                proc.communicate(timeout=10)


def test_real_m4_cutover_restarts_and_rollback(tmp_path):
    if os.environ.get("NAHIDA_REQUIRE_M4") != "1":
        pytest.skip("run the explicit dual-artifact M4 acceptance suite")
    require_native()
    assert os.environ.get("NAHIDA_RUNTIME_PATH"), (
        "M4 requires an explicit host, not a debug fallback"
    )
    binary = _require_m3_binary()
    path = tmp_path / "plugins" / "probe"
    path.mkdir(parents=True)
    (path / "plugin.yaml").write_text(
        'id: m4-probe\nname: M4 Probe\nversion: "1.0.0"\nentrypoint: "probe:Probe"\nenabled: true\nload_phase: post-agent\n',
        encoding="utf-8",
    )
    (path / "probe.py").write_text(PROBE, encoding="utf-8")
    token = secrets.token_hex(24)

    def send(client, text, timeout=5):
        return client.post(
            "/api/send",
            headers={"Idempotency-Key": text},
            json={"target": "probe:private:one", "text": text},
            timeout=timeout,
        )

    with boot(tmp_path, binary, embedded=False, backend="rust", token=token) as (
        client,
        _,
    ):
        assert send(client, "confirmed").json()["message_id"] == "receipt-1"
    with boot(tmp_path, binary, embedded=True, backend="rust", token=token) as (
        client,
        proc,
    ):
        assert send(client, "confirmed").json()["message_id"] == "receipt-1"
        with pytest.raises(httpx.ReadTimeout):
            send(client, "interrupted", timeout=1)
        assert (tmp_path / "receives").read_text().splitlines() == [
            "confirmed",
            "interrupted",
        ]
        proc.kill()
        proc.communicate(timeout=15)
    with boot(tmp_path, binary, embedded=False, backend="python", token=token) as (
        client,
        _,
    ):
        assert send(client, "confirmed").json()["message_id"] == "receipt-1"
        assert send(client, "interrupted").status_code == 409
        status = client.get("/api/coordination").json()
        assert status["unknown"] == 1 and status["dispatching"] == 0
        assert (tmp_path / "receives").read_text().splitlines() == [
            "confirmed",
            "interrupted",
        ]
    with closing(sqlite3.connect(tmp_path / "nahida.db")) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert db.execute("SELECT count(*) FROM coordination_decisions").fetchone() == (
            4,
        )
        assert sorted(
            r[0]
            for r in db.execute(
                "SELECT state FROM coordination_effects WHERE kind='channel_send'"
            )
        ) == ["confirmed", "unknown"]
        assert (
            db.execute(
                "SELECT kind,state,receipt FROM coordination_effects WHERE kind!='channel_send'"
            ).fetchall()
            == [("admin_write", "confirmed", "handler_returned")] * 2
        )
