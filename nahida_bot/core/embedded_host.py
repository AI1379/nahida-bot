"""Awaitable Python host adapter driven by the M3 Rust ``nahida-runtime`` binary.

Unlike ``nahida_bot.cli.start`` (which calls ``asyncio.run(app.run())`` and
registers Python signal handlers), ``EmbeddedHost`` executes on the long-lived
main-thread ``asyncio`` event loop owned by ``nahida-runtime`` while Tokio
handles OS signals (SIGINT / SIGTERM) and process exit orchestration.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from rich.console import Console

from nahida_bot.core.app import Application
from nahida_bot.core.config import Settings
from nahida_bot.core.exec_runner import ExecRunner
from nahida_bot.core.startup_config import StartupOptions

_SIGNAL_MAP: dict[str, signal.Signals] = {
    "SIGINT": signal.SIGINT,
    "SIGTERM": signal.SIGTERM,
}


def verify_embedded_environment(expected_executable: str = "") -> dict[str, Any]:
    """Verify embedded CPython invariants before touching channels or storage."""
    if sys.version_info < (3, 12):
        raise RuntimeError(f"Python >= 3.12 required, found {sys.version}")

    native = importlib.import_module("nahida_exec_native")
    native_file = getattr(native, "__file__", None)
    if native_file is not None:
        raise RuntimeError(
            "Expected built-in nahida_exec_native in embedded host, "
            f"but loaded disk extension: {native_file}"
        )
    if not getattr(native, "BUILTIN_EMBEDDED", False):
        raise RuntimeError("Built-in nahida_exec_native missing BUILTIN_EMBEDDED flag")
    api_version = getattr(native, "API_VERSION", None)
    if api_version != 1:
        raise RuntimeError(f"Incompatible nahida_exec_native API_VERSION={api_version}")

    exe_path = Path(sys.executable)
    if "nahida-runtime" in exe_path.name.lower():
        raise RuntimeError(
            f"sys.executable points to nahida-runtime ({sys.executable!r}); "
            "pass --python-exe pointing to the virtual environment Python interpreter"
        )
    if not expected_executable or not Path(expected_executable).is_file():
        raise RuntimeError(
            "Missing Python interpreter: pass --python-exe pointing to the matching venv"
        )
    if exe_path.absolute() != Path(expected_executable).absolute():
        raise RuntimeError(
            f"sys.executable mismatch: {sys.executable!r} != {expected_executable!r}"
        )

    # Setting sys.executable cannot change the libpython already loaded by Rust.
    # Check the actual child used by the Python supervisor before opening the DB.
    proc = subprocess.run(
        [sys.executable, "-I", "-c", "import sys; print(sys.version_info[:3])"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    child_version = proc.stdout.strip()
    if child_version != str(sys.version_info[:3]):
        raise RuntimeError(
            f"Embedded Python {sys.version_info[:3]} != subprocess Python {child_version}"
        )

    from nahida_bot.agent.control import compatible_agent_module

    return {
        "python_version": list(sys.version_info[:3]),
        "agent_api_version": native.AGENT_API_VERSION
        if compatible_agent_module(native)
        else None,
        "subprocess_python": child_version,
        "sys_executable": sys.executable,
        "builtin_exec_native": True,
        "exec_native_api_version": api_version,
        "plugin_api_version": getattr(native, "PLUGIN_API_VERSION", None)
        if callable(getattr(native, "PluginCatalog", None))
        else None,
        "coordination_api_version": getattr(native, "COORDINATION_API_VERSION", None)
        if all(
            callable(getattr(native, name, None))
            for name in ("SessionLane", "TaskGraph", "PermitPool")
        )
        else None,
    }


class EmbeddedHost:
    """Main-thread asyncio lifecycle controller called from ``nahida-runtime``."""

    def __init__(self) -> None:
        self._tracked: dict[int, asyncio.Task[Any]] = {}
        self._console = Console()
        self._settings: Settings | None = None
        self._resolved_yaml: str | None = None
        self.app: Application | None = None
        self._stop_task: asyncio.Task[None] | None = None

    async def run_tracked(self, inv_id: int, method: str, args: tuple[Any, ...]) -> Any:
        task = asyncio.current_task()
        if task is not None:
            self._tracked[inv_id] = task
        try:
            return await getattr(self, method)(*args)
        finally:
            self._tracked.pop(inv_id, None)

    def cancel_tracked(self, inv_id: int) -> bool:
        task = self._tracked.get(inv_id)
        if task is not None and not task.done():
            return task.cancel()
        return False

    async def self_check(
        self,
        expected_executable: str,
        runtime_version: str,
        platform: str,
    ) -> str:
        """Offline readiness check: no channels, no cron, no webhooks, no DB writes."""
        env_info = verify_embedded_environment(expected_executable)

        sqlite_vec_version: str | None = None
        try:
            sqlite_vec = importlib.import_module("sqlite_vec")
            conn = sqlite3.connect(":memory:")
            try:
                conn.enable_load_extension(True)
                sqlite_vec.load(conn)
                conn.enable_load_extension(False)
                row = conn.execute("select vec_version()").fetchone()
                sqlite_vec_version = str(row[0]) if row else None
            finally:
                conn.close()
        except Exception as exc:
            raise RuntimeError(f"sqlite_vec check failed: {exc}") from exc

        # Confirm the built-in ExecRunner initializes and closes cleanly without
        # spawning any user command.
        runner = ExecRunner(
            runner_backend="rust",
            supervisor_backend="python",
            min_available_memory_mb=0,
            max_concurrency=1,
        )
        try:
            if runner._unavailable_error is not None:
                raise RuntimeError(
                    f"Built-in ExecRunner unavailable: {runner._unavailable_error}"
                )
            if runner._native is None:
                raise RuntimeError(
                    "ExecRunner did not attach built-in NativeExecRunner"
                )
        finally:
            await runner.close()

        return json.dumps(
            {
                "schema": 1,
                "ok": True,
                "platform": platform,
                "runtime_version": runtime_version,
                **env_info,
                "sqlite_vec_version": sqlite_vec_version,
            }
        )

    async def prepare_startup(
        self,
        payload_json: str,
        expected_executable: str,
    ) -> str:
        """Verify environment, resolve config/env, and run preflight checks."""
        verify_embedded_environment(expected_executable)

        prepared = StartupOptions(**json.loads(payload_json)).prepare(self._console)
        if prepared is None:
            return json.dumps({"ok": False, "exit_code": 1})
        self._settings, self._resolved_yaml = prepared
        return json.dumps(
            {
                "ok": True,
                "db_path": str(Path(self._settings.db_path).resolve()),
            }
        )

    async def start_application(self) -> None:
        if self._settings is None:
            raise RuntimeError(
                "prepare_startup() must succeed before start_application()"
            )

        app = Application(
            settings=self._settings,
            config_yaml_path=self._resolved_yaml,
        )
        # Initialize shutdown coordination primitives without installing Python
        # signal handlers (Tokio owns OS signals in M3).
        app._shutdown_event = asyncio.Event()
        app._shutdown_abort_event = asyncio.Event()
        app._shutdown_mode = "drain"
        self.app = app
        self._stop_task = None

        await app.start()

    async def wait_shutdown_event(self) -> None:
        if self.app is None or self.app._shutdown_event is None:
            return
        await self.app._shutdown_event.wait()

    def request_shutdown(self, sig_name: str | None = None) -> None:
        if self.app is None:
            return
        sig = _SIGNAL_MAP.get(sig_name) if sig_name else None
        self.app.request_shutdown(sig)

    async def stop_application(self, force_abort: bool = False) -> None:
        app = self.app
        if app is None:
            return
        if force_abort:
            app._request_shutdown_abort()
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(
                app.stop(
                    mode=app._shutdown_mode,
                    abort_event=app._shutdown_abort_event,
                )
            )
        try:
            await asyncio.shield(self._stop_task)
        finally:
            if self._stop_task.done():
                self._stop_task = None
                self.app = None

    async def drain_remaining_tasks(self) -> None:
        current = asyncio.current_task()
        pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
