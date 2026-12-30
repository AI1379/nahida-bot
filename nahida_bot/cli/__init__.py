"""Command-line interface."""

import asyncio
import importlib
import sys
from pathlib import Path
from typing import Annotated

import structlog

import typer
from rich.console import Console
from rich.table import Table

from nahida_bot.cli.auth_commands import auth_app
from nahida_bot.cli.bootstrap_commands import bootstrap_app
from nahida_bot.cli.config_commands import config_app
from nahida_bot.cli.token_commands import token_app
from nahida_bot.cli.webui_commands import webui_app
from nahida_bot.core.app import Application
from nahida_bot.core.config import (
    find_config_yaml,
    find_env_path,
    load_settings,
)
from nahida_bot.core.instance_lock import (
    InstanceAlreadyRunningError,
    acquire_instance_lock,
)
from nahida_bot.core.runtime_launcher import (
    launch_rust_runtime,
    probe_runtime_binary,
    resolve_runtime_binary,
)
from nahida_bot.core.startup_config import StartupOptions

logger = structlog.get_logger(__name__)
console = Console()

app = typer.Typer(help="Nahida Bot - LLM Chatbot Framework")
app.add_typer(bootstrap_app, name="bootstrap")
app.add_typer(config_app, name="config")
app.add_typer(auth_app, name="auth")
app.add_typer(webui_app, name="webui")
app.add_typer(token_app, name="tokens")


def _validate_runtime(value: str) -> str:
    selected = value.strip().lower()
    if selected not in {"python", "rust"}:
        raise typer.BadParameter("expected 'python' or 'rust'")
    return selected


RuntimeOption = Annotated[
    str,
    typer.Option(
        "--runtime",
        envvar="NAHIDA_RUNTIME_BACKEND",
        callback=_validate_runtime,
        help="Process startup runtime: 'python' (default) or 'rust' (M3 nahida-runtime).",
    ),
]
RuntimePathOption = Annotated[
    str | None,
    typer.Option(
        "--runtime-path",
        envvar="NAHIDA_RUNTIME_PATH",
        help="Explicit path to the nahida-runtime binary.",
    ),
]


@app.command()
def version() -> None:
    """Show version information."""
    from nahida_bot.version import get_version_info

    info = get_version_info()
    console.print(f"Nahida Bot v{info['version']}")
    if info["git_hash"]:
        console.print(f"  git: {info['git_hash']}")


@app.command()
def start(
    config_yaml: str | None = typer.Option(
        None,
        "--config-yaml",
        "--config",
        "-c",
        help="Path to YAML configuration file (default: ./config.yaml or $NAHIDA_CONFIG)",
    ),
    env_path: str | None = typer.Option(
        None,
        "--env",
        help="Path to .env file (default: ./.env or $ENV_PATH)",
    ),
    debug: bool = typer.Option(False, help="Enable debug mode"),
    log_file: str | None = typer.Option(None, help="Path to application log file"),
    log_file_level: str | None = typer.Option(
        None, help="File log level; defaults to log_level"
    ),
    log_file_max_bytes: int | None = typer.Option(
        None,
        "--log-file-max-bytes",
        help="Rotate log file at this size in bytes; 0 disables rotation.",
    ),
    log_file_backup_count: int | None = typer.Option(
        None,
        "--log-file-backup-count",
        help="Number of rotated backup files to keep.",
    ),
    skip_preflight: bool = typer.Option(
        False,
        "--skip-preflight",
        help="Skip the pre-flight readiness checks before starting.",
    ),
    runtime: RuntimeOption = "python",
    runtime_path: RuntimePathOption = None,
) -> None:
    """Start the Nahida Bot application."""
    options = StartupOptions(
        config_yaml=config_yaml,
        env_path=env_path,
        debug=debug,
        log_file=log_file,
        log_file_level=log_file_level,
        log_file_max_bytes=log_file_max_bytes,
        log_file_backup_count=log_file_backup_count,
        skip_preflight=skip_preflight,
    )

    if runtime == "rust":
        if sys.platform not in {"win32", "linux"}:
            console.print(
                f"[bold red]Rust startup runtime is not validated on {sys.platform}.[/bold red]"
            )
            raise typer.Exit(1)
        binary = resolve_runtime_binary(runtime_path)
        if binary is None:
            console.print(
                "[bold red]nahida-runtime binary not found.[/bold red]\n"
                "Build it with: uv run --no-sync python scripts/build_m3_runtime.py --release\n"
                "Or pass --runtime-path /path/to/nahida-runtime (or fall back to --runtime python)."
            )
            raise typer.Exit(1)

        try:
            rc = launch_rust_runtime(binary, options.rust_args())
        except OSError as exc:
            console.print(f"Failed to launch nahida-runtime: {exc}", markup=False)
            raise typer.Exit(1) from exc
        if rc != 0:
            raise typer.Exit(rc)
        return

    prepared = options.prepare(console)
    if prepared is None:
        raise typer.Exit(1)
    settings, resolved_yaml = prepared
    try:
        instance_lock = acquire_instance_lock(settings.db_path, host_mode="python")
    except InstanceAlreadyRunningError as exc:
        console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(3) from exc

    with instance_lock:
        app_instance = Application(settings=settings, config_yaml_path=resolved_yaml)
        try:
            asyncio.run(app_instance.run())
        except KeyboardInterrupt:
            console.print("[bold yellow]Shutdown complete[/bold yellow]")


def _python_runner_check(required: bool) -> tuple[str, str, str]:
    """Only the Python host needs the extension installed as a wheel."""
    name = "nahida_exec_native"
    severity = "fail" if required else "warn"
    try:
        native_mod = importlib.import_module(name)
    except (ImportError, OSError) as exc:
        return name, severity, f"Python extension unavailable: {exc}"
    api_ver = getattr(native_mod, "API_VERSION", None)
    if api_ver != 1:
        return name, severity, f"unexpected API_VERSION={api_ver}"
    return name, "pass", f"API v{api_ver} ({native_mod.__file__})"


@app.command()
def doctor(
    config_yaml: str | None = typer.Option(
        None,
        "--config-yaml",
        "--config",
        "-c",
        help="Path to YAML configuration file (default: ./config.yaml)",
    ),
    env_path: str | None = typer.Option(
        None,
        "--env",
        help="Path to .env file (default: ./.env)",
    ),
    runtime: RuntimeOption = "python",
    runtime_path: RuntimePathOption = None,
) -> None:
    """Run diagnostic checks against the current environment and config."""
    import shutil

    from nahida_bot.agent.control import AGENT_API_VERSION, require_agent_native
    from nahida_bot.core.config_validation import validate_settings
    from nahida_bot.core.preflight import check_readiness

    console.print("[bold cyan]Running diagnostics...[/bold cyan]\n")

    # Each row: (name, severity, detail) where severity in {pass, warn, fail}.
    rows: list[tuple[str, str, str]] = []

    py_ok = sys.version_info >= (3, 12)
    rows.append(
        (
            "Python >= 3.12",
            "pass" if py_ok else "fail",
            f"current: {sys.version.split()[0]}",
        )
    )

    rows.append(
        (
            "uv installed",
            "pass" if shutil.which("uv") else "warn",
            "recommended for dependency management",
        )
    )

    resolved_yaml = find_config_yaml(config_yaml)
    rows.append(
        (
            "config.yaml found",
            "pass" if resolved_yaml else "warn",
            f"resolved: {resolved_yaml or '(none — using built-in defaults)'}",
        )
    )

    resolved_env = find_env_path(env_path)
    rows.append(
        (
            ".env found",
            "pass" if resolved_env else "warn",
            f"resolved: {resolved_env or '(none)'}",
        )
    )

    settings = None
    try:
        settings = load_settings(config_yaml=resolved_yaml, env_path=resolved_env)
        rows.append(("config loads & parses", "pass", "settings loaded"))
    except Exception as exc:
        rows.append(("config loads & parses", "fail", f"{type(exc).__name__}: {exc}"))

    if settings is not None:
        from nahida_bot.db.repositories.sqlite_provider_credential_repo import (
            stored_provider_ids,
        )

        authenticated_provider_ids = stored_provider_ids(settings.db_path)
        vreport = validate_settings(
            settings,
            authenticated_provider_ids=authenticated_provider_ids,
        )
        sev = "pass" if not vreport.issues else ("fail" if vreport.errors else "warn")
        rows.append(
            (
                "config validate",
                sev,
                f"{vreport.errors} error(s), {vreport.warnings} warning(s)"
                if vreport.issues
                else "no issues",
            )
        )

        pre = check_readiness(
            settings,
            authenticated_provider_ids=authenticated_provider_ids,
        )
        sev = "pass" if not pre.issues else ("fail" if pre.errors else "warn")
        rows.append(
            (
                "readiness (provider)",
                sev,
                "; ".join(i.message for i in pre.issues)
                or "at least one usable provider configured",
            )
        )

        db_path = Path(settings.db_path)
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            probe = db_path.parent / ".nahida_doctor_probe"
            probe.touch()
            probe.unlink()
            rows.append(("db path writable", "pass", str(db_path)))
        except OSError as exc:
            rows.append(("db path writable", "fail", f"not writable: {exc}"))
    else:
        rows.append(("config validate", "fail", "skipped (settings failed to load)"))
        rows.append(("readiness (provider)", "fail", "skipped"))
        rows.append(("db path writable", "fail", "skipped"))

    webui_dist = Path("webui/dist/index.html")
    rows.append(
        (
            "WebUI built",
            "pass" if webui_dist.is_file() else "warn",
            "webui/dist present"
            if webui_dist.is_file()
            else "run `pnpm webui:build` to enable the WebUI",
        )
    )

    native_agent = (
        settings is not None and settings.agent_runtime.loop_backend == "rust"
    )
    if runtime == "python" and native_agent:
        try:
            require_agent_native()
        except (RuntimeError, OSError) as exc:
            rows.append(("M6 agent loop", "fail", str(exc)))
        else:
            rows.append(("M6 agent loop", "pass", f"wheel API v{AGENT_API_VERSION}"))

    native_plugins = (
        settings is not None and settings.agent_runtime.plugin_backend == "rust"
    )
    if settings is not None:
        from nahida_bot.plugins.plugin_preflight import catalog_checks

        rows.extend(catalog_checks(settings))
    if runtime == "python" and native_plugins:
        from nahida_bot.plugins.catalog import require_plugin_native

        try:
            require_plugin_native()
        except (RuntimeError, OSError) as exc:
            rows.append(("M5 plugin catalog", "fail", str(exc)))
        else:
            rows.append(("M5 plugin catalog", "pass", "wheel API v1"))

    native_coordination = (
        settings is not None and settings.agent_runtime.coordination_backend == "rust"
    )
    if runtime == "python" and native_coordination:
        from nahida_bot.core.task_runtime.native_lane import require_native

        try:
            require_native()
        except (RuntimeError, OSError) as exc:
            rows.append(("M4 coordination", "fail", str(exc)))
        else:
            rows.append(("M4 coordination", "pass", "wheel API v1"))

    if runtime == "python":
        rows.append(
            _python_runner_check(
                required=settings is not None
                and settings.execution.runner_backend == "rust"
            )
        )

    runtime_bin = resolve_runtime_binary(runtime_path)
    unavailable = "fail" if runtime == "rust" else "warn"
    if runtime_bin is None:
        detail = "not found; set --runtime-path or build with scripts/build_m3_runtime.py --release"
        rows.append(("nahida-runtime (M3)", unavailable, detail))
    else:
        ok, detail, report = probe_runtime_binary(runtime_bin)
        if runtime == "rust" and native_agent:
            agent_ready = (
                ok and report and report.get("agent_api_version") == AGENT_API_VERSION
            )
            rows.append(
                (
                    "M6 agent loop",
                    "pass" if agent_ready else "fail",
                    f"built-in API v{AGENT_API_VERSION}"
                    if agent_ready
                    else "rebuild M6 host",
                )
            )
        if runtime == "rust" and native_plugins:
            catalog_ready = ok and report and report.get("plugin_api_version") == 1
            rows.append(
                (
                    "M5 plugin catalog",
                    "pass" if catalog_ready else "fail",
                    "built-in API v1" if catalog_ready else "rebuild M5 host",
                )
            )
        if runtime == "rust" and native_coordination:
            ready = ok and report and report.get("coordination_api_version") == 1
            rows.append(
                (
                    "M4 coordination",
                    "pass" if ready else "fail",
                    "built-in API v1" if ready else "rebuild M4 host",
                )
            )
        rows.append(("nahida-runtime (M3)", "pass" if ok else unavailable, detail))

    table = Table(title="Diagnostic Report")
    table.add_column("Check", style="cyan")
    table.add_column("Status")
    table.add_column("Detail", style="dim")
    for name, sev, detail in rows:
        if sev == "pass":
            status_str = "[green]PASS[/green]"
        elif sev == "warn":
            status_str = "[yellow]WARN[/yellow]"
        else:
            status_str = "[red]FAIL[/red]"
        table.add_row(name, status_str, detail)
    console.print(table)

    if any(sev == "fail" for _, sev, _ in rows):
        console.print("[bold red]Some checks failed. See the table above.[/bold red]")
        raise typer.Exit(1)
    console.print("[bold green]No blocking issues found.[/bold green]")


def main() -> None:
    """Main CLI entry point."""
    app()


if __name__ == "__main__":
    main()
