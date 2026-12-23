"""Python-side host shim driven by the M2b Rust embedding probe.

Runs on the main thread's long-lived asyncio event loop while Rust Tokio worker
threads invoke plugin handlers and service reentrant SDK callbacks.
"""

from __future__ import annotations

import asyncio
import contextvars
import importlib
import json
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Coroutine

import _nahida_embed_host as host_bridge
import httpx
import nahida_exec_native

from nahida_bot.core.app import Application
from nahida_bot.core.config import (
    ExecutionConfig,
    Settings,
    WebAPIConfigModel,
    WebUIConfigModel,
)
from nahida_bot.core.exceptions import StartupError
from nahida_bot.core.exec_runner import ExecRunner
from nahida_bot.plugins.todo.plugin import TodoPlugin
from nahida_bot_sdk import InboundMessage, PluginManifest
from nahida_bot_sdk.testing import MockBotAPI, load_plugin_for_test
from nahida_plugin_echo.plugin import EchoPlugin

_CURRENT_HANDLE: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "m2b_handle_id", default=None
)
_CURRENT_ACTOR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "m2b_actor_account_key", default=""
)


class EmbeddedBotAPI(MockBotAPI):
    """Minimal BotAPI delegating durable CAS operations back into Rust."""

    def __init__(self, plugin_id: str) -> None:
        self.plugin_id = plugin_id
        self.commands: dict[str, Callable[..., Any]] = {}
        self.tools: dict[str, Callable[..., Any]] = {}
        self.services: dict[str, Callable[..., Any]] = {}
        self.surface_providers: dict[str, Callable[..., Any]] = {}
        self.refreshes: list[str] = []
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    @property
    def actor_account_key(self) -> str:
        return _CURRENT_ACTOR.get()

    def register_command(self, name: str, handler: Any, **_kwargs: Any) -> Any:
        self.commands[name] = handler
        return lambda: self.commands.pop(name, None)

    def register_tool(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: Any,
        **_kwargs: Any,
    ) -> Any:
        del description, parameters
        self.tools[name] = handler
        return lambda: self.tools.pop(name, None)

    def register_plugin_service(self, name: str, handler: Any, **_kwargs: Any) -> Any:
        self.services[name] = handler
        return lambda: self.services.pop(name, None)

    def register_desktop_surface_provider(self, surface_id: str, provider: Any) -> Any:
        self.surface_providers[surface_id] = provider
        return lambda: self.surface_providers.pop(surface_id, None)

    def request_desktop_surface_refresh(self, surface_id: str) -> None:
        self.refreshes.append(surface_id)

    def spawn_interval_task(
        self,
        name: str,
        coro_fn: Callable[[], Coroutine[Any, Any, None]],
        interval_seconds: float,
    ) -> Any:
        async def _runner() -> None:
            while True:
                await asyncio.sleep(interval_seconds)
                await coro_fn()

        task = asyncio.create_task(_runner(), name=f"{self.plugin_id}:{name}")
        self._tasks[name] = task
        return task

    def cancel_task(self, name: str) -> None:
        task = self._tasks.pop(name, None)
        if task is not None and not task.done():
            task.cancel()

    async def shutdown_tasks(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def plugin_data_get(self, key: str) -> Any:
        handle = _CURRENT_HANDLE.get()
        if handle is None:
            raise PermissionError("No active invocation handle")
        raw = await host_bridge.data_get(handle, key)
        return None if raw is None else json.loads(raw)

    async def plugin_data_list(self, prefix: str = "") -> dict[str, Any]:
        handle = _CURRENT_HANDLE.get()
        if handle is None:
            raise PermissionError("No active invocation handle")
        raw = await host_bridge.data_list(handle, prefix)
        return json.loads(raw)

    async def plugin_data_compare_and_set(
        self, key: str, expected: Any, value: Any
    ) -> bool:
        handle = _CURRENT_HANDLE.get()
        if handle is None:
            raise PermissionError("No active invocation handle")
        expected_json = None if expected is None else json.dumps(expected)
        value_json = json.dumps(value)
        return bool(await host_bridge.data_cas(handle, key, expected_json, value_json))


class ProbeRuntime:
    """Holds active plugin instances and tracks in-flight callback tasks."""

    def __init__(self) -> None:
        self.echo_api: EmbeddedBotAPI | None = None
        self.echo_plugin: EchoPlugin | None = None
        self.todo_api: EmbeddedBotAPI | None = None
        self.todo_plugin: TodoPlugin | None = None
        self.tracked: dict[int, asyncio.Task[Any]] = {}
        self.leaked_handle: int | None = None

    async def run_tracked(self, inv_id: int, method: str, args: tuple[Any, ...]) -> Any:
        task = asyncio.current_task()
        if task is not None:
            self.tracked[inv_id] = task
        try:
            return await getattr(self, method)(*args)
        finally:
            self.tracked.pop(inv_id, None)

    def cancel_tracked(self, inv_id: int) -> bool:
        task = self.tracked.get(inv_id)
        if task is not None and not task.done():
            return task.cancel()
        return False

    async def check_environment(
        self, expected_executable: str, supervisor_path: str
    ) -> str:
        # 1. Confirm built-in modules came from the Rust binary, not disk wheels.
        native_file = getattr(nahida_exec_native, "__file__", None)
        if native_file is not None:
            raise RuntimeError(
                f"Expected built-in nahida_exec_native, got disk module: {native_file}"
            )
        if not getattr(nahida_exec_native, "BUILTIN_EMBEDDED", False):
            raise RuntimeError("Missing BUILTIN_EMBEDDED marker on nahida_exec_native")
        if getattr(host_bridge, "HOST_API_VERSION", None) != 1:
            raise RuntimeError("Unexpected _nahida_embed_host version")

        # 2. Confirm sys.executable launches Python, NOT the Rust probe binary.
        if sys.executable != expected_executable:
            raise RuntimeError(
                f"sys.executable mismatch: {sys.executable!r} != {expected_executable!r}"
            )
        proc = subprocess.run(
            [sys.executable, "-c", "import sys; print(sys.version_info[:3])"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        subproc_out = proc.stdout.strip()

        # 3. Verify sqlite3 + sqlite-vec extension loading in embedded CPython.
        sqlite_vec = importlib.import_module("sqlite_vec")
        conn = sqlite3.connect(":memory:")
        try:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            vec_version = conn.execute("select vec_version()").fetchone()[0]
        finally:
            conn.close()

        # 4. Run a real command through the shared built-in nahida_exec_native pool.
        runner = ExecRunner(
            runner_backend="rust",
            supervisor_backend="rust" if supervisor_path else "python",
            supervisor_path=supervisor_path,
            min_available_memory_mb=0,
            max_concurrency=1,
        )
        try:
            if runner._unavailable_error is not None:
                raise RuntimeError(
                    f"Built-in ExecRunner unavailable: {runner._unavailable_error}"
                )
            res = await runner.run(
                f'"{sys.executable}" -c "print(\'m2b-exec-ok\')"',
                timeout=10,
                cwd=None,
                env=None,
            )
            if not res.succeeded or res.stdout.strip() != "m2b-exec-ok":
                raise RuntimeError(f"Built-in ExecRunner failed: {res!r}")
        finally:
            await runner.close()

        return json.dumps(
            {
                "python_version": list(sys.version_info[:3]),
                "sys_executable": sys.executable,
                "subprocess_output": subproc_out,
                "sqlite_vec_version": vec_version,
                "builtin_exec_native": True,
                "exec_stdout": res.stdout.strip(),
            }
        )

    async def check_full_application_lifecycle(
        self, repo_root: str, supervisor_path: str
    ) -> str:
        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        def _make_settings(tmp: Path, port: int) -> Settings:
            return Settings(
                app_name="Nahida M2b Probe",
                log_level="WARNING",
                db_path=str(tmp / "nahida.db"),
                workspace_base_dir=str(tmp / "workspace"),
                exec_venv_path="",
                plugin_paths=[str(Path(repo_root) / "plugins")],
                discover_builtin_channels=False,
                execution=ExecutionConfig(
                    runner_backend="rust",
                    supervisor_backend="rust" if supervisor_path else "python",
                    supervisor_path=supervisor_path,
                    min_available_memory_mb=0,
                    max_concurrency=2,
                ),
                webapi=WebAPIConfigModel(
                    enabled=True,
                    host="127.0.0.1",
                    port=port,
                ),
                webui=WebUIConfigModel(enabled=False),
            )

        with tempfile.TemporaryDirectory(prefix="nahida-m2b-app-") as td:
            tmp = Path(td)
            port = _free_port()

            # Pass 1: Cold boot -> /api/health -> built-in exec -> graceful drain stop.
            sigint_before = signal.getsignal(signal.SIGINT)
            app1 = Application(settings=_make_settings(tmp, port))
            try:
                await app1.initialize()
                await app1.start()
                if not app1.is_initialized or not app1.is_started:
                    raise RuntimeError("Application did not reach started state")
                if app1.exec_runner._native is None:
                    raise RuntimeError(
                        f"Application did not attach built-in NativeExecRunner: "
                        f"{app1.exec_runner._unavailable_error}"
                    )
                sigint_during = signal.getsignal(signal.SIGINT)
                sigint_hijacked = sigint_during != sigint_before
                if sigint_hijacked:
                    raise RuntimeError(
                        f"WebAPI/uvicorn mutated SIGINT handler: {sigint_before!r} -> {sigint_during!r}"
                    )

                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.get(f"http://127.0.0.1:{port}/api/health")
                    if resp.status_code != 200:
                        raise RuntimeError(
                            f"Health check failed: {resp.status_code} {resp.text}"
                        )
                    health1 = resp.json()
                    if health1.get("status") != "ok":
                        raise RuntimeError(f"Unhealthy payload: {health1}")

                exec_res = await app1.exec_runner.run(
                    f'"{sys.executable}" -c "print(\'app-exec-ok\')"',
                    timeout=10,
                    cwd=None,
                    env=None,
                )
                if not exec_res.succeeded or exec_res.stdout.strip() != "app-exec-ok":
                    raise RuntimeError(f"App exec failed: {exec_res!r}")

                loaded_plugins = (
                    len(app1.plugin_manager.list_plugins())
                    if app1.plugin_manager is not None
                    else 0
                )
            finally:
                await app1.stop(mode="drain")

            if app1.is_started:
                raise RuntimeError("Application remained started after stop()")

            # Pass 2: Clean restart on the same SQLite DB and same port.
            app2 = Application(settings=_make_settings(tmp, port))
            try:
                await app2.initialize()
                await app2.start()
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp2 = await client.get(f"http://127.0.0.1:{port}/api/health")
                    if resp2.status_code != 200 or resp2.json().get("status") != "ok":
                        raise RuntimeError(
                            f"Restart health failed: {resp2.status_code} {resp2.text}"
                        )
            finally:
                await app2.stop(mode="drain")

            # Pass 3: Partial startup failure (port conflict) must clean up cleanly.
            busy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                busy_sock.bind(("127.0.0.1", 0))
                busy_sock.listen(1)
                busy_port = int(busy_sock.getsockname()[1])
                app3 = Application(settings=_make_settings(tmp, busy_port))
                partial_failed_as_expected = False
                try:
                    await app3.initialize()
                    await app3.start()
                except StartupError:
                    partial_failed_as_expected = True
                finally:
                    await app3.stop(mode="abort")
                if not partial_failed_as_expected:
                    raise RuntimeError(
                        "Expected StartupError when WebAPI port is occupied"
                    )
            finally:
                busy_sock.close()

            # Restore original SIGINT handler if uvicorn mutated it.
            if signal.getsignal(signal.SIGINT) != sigint_before:
                signal.signal(signal.SIGINT, sigint_before)

            return json.dumps(
                {
                    "health_status": health1.get("status"),
                    "loaded_plugins": loaded_plugins,
                    "restart_ok": True,
                    "partial_failure_cleanup_ok": True,
                    "uvicorn_mutated_sigint": sigint_hijacked,
                }
            )

    async def load_plugins(self) -> None:
        echo_api = EmbeddedBotAPI("echo")
        echo_manifest = PluginManifest(
            id="echo", name="Echo", version="0.1.0", entrypoint="echo"
        )
        echo_plugin = EchoPlugin(api=echo_api, manifest=echo_manifest)
        await load_plugin_for_test(echo_plugin)
        await echo_plugin.on_enable()
        self.echo_api = echo_api
        self.echo_plugin = echo_plugin

        todo_api = EmbeddedBotAPI("todo")
        todo_manifest = PluginManifest(
            id="todo", name="Todo", version="0.1.0", entrypoint="todo", config={}
        )
        todo_plugin = TodoPlugin(api=todo_api, manifest=todo_manifest)
        await load_plugin_for_test(todo_plugin)
        await todo_plugin.on_enable()
        self.todo_api = todo_api
        self.todo_plugin = todo_plugin

    async def unload_plugins(self) -> None:
        if self.todo_plugin is not None:
            await self.todo_plugin.on_disable()
            await self.todo_plugin.on_unload()
        if self.todo_api is not None:
            await self.todo_api.shutdown_tasks()
        self.todo_plugin = None
        self.todo_api = None

        if self.echo_plugin is not None:
            await self.echo_plugin.on_disable()
            await self.echo_plugin.on_unload()
        if self.echo_api is not None:
            await self.echo_api.shutdown_tasks()
        self.echo_plugin = None
        self.echo_api = None

    async def invoke_echo(
        self, handle_id: int, session_id: str, cmd_name: str, args: str
    ) -> str:
        # Validate handle through Rust before dispatching.
        actor = host_bridge.handle_actor(handle_id)
        if self.echo_api is None or cmd_name not in self.echo_api.commands:
            raise RuntimeError(f"Command not registered: {cmd_name}")
        tok_h = _CURRENT_HANDLE.set(handle_id)
        tok_a = _CURRENT_ACTOR.set(actor)
        try:
            inbound = InboundMessage(
                message_id=f"m2b-{handle_id}",
                platform="test",
                chat_id=session_id,
                user_id=actor,
                text=f"/{cmd_name} {args}".strip(),
                raw_event={},
            )
            result = await self.echo_api.commands[cmd_name](
                args=args, inbound=inbound, session_id=session_id
            )
            return result.message.text if result.message is not None else ""
        finally:
            _CURRENT_ACTOR.reset(tok_a)
            _CURRENT_HANDLE.reset(tok_h)

    async def invoke_todo_tool(
        self, handle_id: int, tool_name: str, kwargs_json: str
    ) -> str:
        actor = host_bridge.handle_actor(handle_id)
        if self.todo_api is None or tool_name not in self.todo_api.tools:
            raise RuntimeError(f"Tool not registered: {tool_name}")
        kwargs = json.loads(kwargs_json)
        tok_h = _CURRENT_HANDLE.set(handle_id)
        tok_a = _CURRENT_ACTOR.set(actor)
        try:
            return str(await self.todo_api.tools[tool_name](**kwargs))
        finally:
            _CURRENT_ACTOR.reset(tok_a)
            _CURRENT_HANDLE.reset(tok_h)

    async def invoke_concurrent_probe(
        self, handle_id: int, mode: str, delay_ms: int
    ) -> str:
        actor = host_bridge.handle_actor(handle_id)
        tok_h = _CURRENT_HANDLE.set(handle_id)
        tok_a = _CURRENT_ACTOR.set(actor)
        try:
            if mode == "capture_handle":
                self.leaked_handle = handle_id
            await asyncio.sleep(delay_ms / 1000.0)
            if mode == "raise":
                raise ValueError(f"synthetic-error:{actor}")
            observed_actor = _CURRENT_ACTOR.get()
            if observed_actor != actor:
                raise RuntimeError(
                    f"ContextVar leaked: expected {actor}, saw {observed_actor}"
                )
            if mode == "write":
                applied = await host_bridge.data_cas(
                    handle_id, f"race:{handle_id}", None, json.dumps({"actor": actor})
                )
                return f"wrote:{actor}:{applied}"
            return f"ok:{actor}"
        finally:
            _CURRENT_ACTOR.reset(tok_a)
            _CURRENT_HANDLE.reset(tok_h)

    async def try_leaked_handle_write(self) -> bool:
        if self.leaked_handle is None:
            raise RuntimeError("No leaked handle recorded")
        try:
            await host_bridge.data_cas(
                self.leaked_handle, "leaked:key", None, json.dumps({"bad": True})
            )
            return False  # Should have been rejected!
        except PermissionError:
            return True

    def context_is_clean(self) -> bool:
        return _CURRENT_HANDLE.get() is None and _CURRENT_ACTOR.get() == ""

    async def drain_remaining_tasks(self) -> None:
        current = asyncio.current_task()
        pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def live_task_count(self) -> int:
        # Exclude the currently executing task (if called inside a task) by
        # counting all non-done tasks in the loop.
        loop = asyncio.get_running_loop()
        return sum(1 for t in asyncio.all_tasks(loop) if not t.done())


_PROBE = ProbeRuntime()


def get_probe() -> ProbeRuntime:
    return _PROBE
