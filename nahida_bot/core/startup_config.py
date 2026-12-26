"""Configuration and preflight shared by the Python and embedded entrypoints."""

from __future__ import annotations

from dataclasses import dataclass

from rich.console import Console

from nahida_bot.core.config import (
    Settings,
    find_config_yaml,
    find_env_path,
    load_settings,
)
from nahida_bot.core.preflight import check_readiness


@dataclass(frozen=True, slots=True)
class StartupOptions:
    """Matches the Rust StartPayload. Only the final process loads settings."""

    config_yaml: str | None = None
    env_path: str | None = None
    debug: bool = False
    log_file: str | None = None
    log_file_level: str | None = None
    log_file_max_bytes: int | None = None
    log_file_backup_count: int | None = None
    skip_preflight: bool = False

    def _log_overrides(self) -> dict[str, str | int]:
        values = {
            "log_file": self.log_file,
            "log_file_level": self.log_file_level,
            "log_file_max_bytes": self.log_file_max_bytes,
            "log_file_backup_count": self.log_file_backup_count,
        }
        return {key: value for key, value in values.items() if value is not None}

    def rust_args(self) -> list[str]:
        args: list[str] = []
        if self.config_yaml is not None:
            args.extend(["--config-yaml", self.config_yaml])
        if self.env_path is not None:
            args.extend(["--env", self.env_path])
        if self.debug:
            args.append("--debug")
        for key, value in self._log_overrides().items():
            args.extend(["--" + key.replace("_", "-"), str(value)])
        if self.skip_preflight:
            args.append("--skip-preflight")
        return args

    def prepare(self, console: Console) -> tuple[Settings, str | None] | None:
        config = find_config_yaml(self.config_yaml)
        env = find_env_path(self.env_path)
        settings = load_settings(
            config_yaml=config, env_path=env, debug=self.debug, **self._log_overrides()
        )
        console.print(
            f"[bold cyan]Config:[/bold cyan] {config or '(defaults, no config.yaml found)'}"
        )
        console.print(f"[bold cyan]Env:[/bold cyan]     {env or '(no .env found)'}")
        console.print(f"[bold cyan]Starting {settings.app_name}...[/bold cyan]")
        console.print(f"Debug mode: {settings.debug}")
        console.print(f"Log level: {settings.log_level}")
        if settings.log_file:
            console.print(
                f"Log file: {settings.log_file} "
                f"({settings.log_file_level or settings.log_level})"
            )
        if settings.webapi.enabled:
            host = settings.webapi.host or settings.host
            port = settings.webapi.port or settings.port
            console.print(f"Listening on {host}:{port}")

        if not self.skip_preflight and not _ready(settings, console):
            return None
        return settings, config


def _ready(settings: Settings, console: Console) -> bool:
    from nahida_bot.db.repositories.sqlite_provider_credential_repo import (
        stored_provider_ids,
    )

    report = check_readiness(
        settings, authenticated_provider_ids=stored_provider_ids(settings.db_path)
    )
    if not report.issues:
        return True
    console.print("[bold yellow]Pre-flight checks found issues:[/bold yellow]")
    for issue in report.issues:
        tag = (
            "[bold red]ERROR[/bold red]"
            if issue.severity == "error"
            else "[bold yellow]WARN [/bold yellow]"
        )
        console.print(f"  {tag} {issue.message}")
        if issue.hint:
            console.print(f"         [dim]{issue.hint}[/dim]")
    if report.errors:
        console.print(
            "\n[bold red]Blocking errors detected. Aborting start.[/bold red]"
        )
        return False
    console.print(
        "\n[dim]Continuing because these are warnings. The bot may be "
        "unable to respond until fixed.[/dim]"
    )
    return True
