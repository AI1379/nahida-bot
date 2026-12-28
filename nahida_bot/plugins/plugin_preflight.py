"""Import-free manifest and SDK compatibility checks for doctor."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from nahida_bot.plugins.manifest import PluginManifest, parse_manifest

if TYPE_CHECKING:
    from nahida_bot.core.config import Settings


class _Usage(ast.NodeVisitor):
    """Identify concrete host dependencies without importing plugin code."""

    PORTS = {
        "scheduler_service",
        "get_document_store_manager",
        "get_media_store",
        "get_provider_manager",
        "get_model_router",
        "exec_runner",
        "resolve_workspace_path",
        "get_workspace_root",
    }

    def __init__(self) -> None:
        self.notes: set[str] = set()

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if (node.module or "").split(".")[0] == "nahida_bot":
            self.notes.add("internal imports")

    def visit_Import(self, node: ast.Import) -> None:
        if any(item.name.split(".")[0] == "nahida_bot" for item in node.names):
            self.notes.add("internal imports")

    def _member(self, obj: ast.expr, name: str) -> None:
        if name in self.PORTS:
            self.notes.add(name)
        if name in {"Thread", "create_task", "ensure_future"}:
            self.notes.add("owned background work")
        base = obj.id if isinstance(obj, ast.Name) else getattr(obj, "attr", "")
        if name.startswith("_") and base in {"api", "_api"}:
            self.notes.add("private SDK")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._member(node.value, node.attr)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
        ):
            key = node.args[1]
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                self._member(node.args[0], key.value)
        self.generic_visit(node)


def usage(directory: Path) -> set[str]:
    """Report compatibility clues, never display source text or settings."""
    visitor = _Usage()
    root = directory.resolve()
    for folder, dirs, files in directory.walk():
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(".")
            and d not in ("tests", "__pycache__", "node_modules")
        ]
        for file in files:
            if not file.endswith(".py"):
                continue
            path = folder / file
            try:
                if (
                    not path.resolve().is_relative_to(root)
                    or path.stat().st_size > 2_000_000
                ):
                    visitor.notes.add("unscanned source")
                    continue
                visitor.visit(ast.parse(path.read_text(encoding="utf-8-sig")))
            except (ValueError, RecursionError, OSError, SyntaxError):
                visitor.notes.add("unscanned source")
    return visitor.notes


def _manifests(settings: Settings) -> Iterator[Path]:
    root = Path(__file__).resolve().parents[1]
    roots = [root / "plugins"]
    if settings.discover_builtin_channels:
        roots.append(root / "channels")
    roots.extend(Path(p).resolve() for p in settings.plugin_paths)
    for folder in roots:
        own = folder / "plugin.yaml"
        if own.is_file():
            yield own
        else:
            yield from sorted(folder.glob("*/plugin.yaml"))


def _check(
    settings: Settings, manifest: PluginManifest, path: Path
) -> tuple[str, str, str]:
    owner = manifest.id
    overrides = (settings.model_extra or {}).get(owner)
    enabled = (
        overrides.get("enabled", manifest.enabled)
        if isinstance(overrides, dict)
        else manifest.enabled
    )
    trusted = settings.agent_runtime.trusted_plugin_ids
    gateway = manifest.runtimes.gateway
    severity = "pass"
    if owner in ("host.desktop", "host.runtime") or ":" in owner:
        severity = "fail"
        detail = "reserved plugin ID"
    elif trusted is not None and owner not in trusted:
        severity = "fail" if enabled else "warn"
        detail = (
            "not approved for this host, review before adding to trusted_plugin_ids"
        )
    elif gateway is None:
        detail = "facet only, no Python import"
    elif gateway.isolation != "embedded":
        severity = "fail" if enabled else "warn"
        detail = "requires process isolation, keep disabled until an isolated host is available"
    else:
        detail = "trusted Python / PyO3"
        clues = usage(path.parent)
        if clues:
            detail += ". Review for isolation: " + ", ".join(sorted(clues))
        if (
            not path.resolve().is_relative_to(Path(__file__).resolve().parents[1])
            and "private SDK" in clues
        ):
            severity = "warn"
            detail += ". Replace private calls with BotAPI methods."
    if not enabled:
        detail = "disabled. " + detail
    return f"Plugin {owner}", severity, detail


def catalog_checks(settings: Settings) -> list[tuple[str, str, str]]:
    rows = []
    seen: dict[str, Path] = {}
    for path in _manifests(settings):
        try:
            manifest = parse_manifest(path)
        except Exception:
            rows.append(
                (
                    "Plugin manifest",
                    "fail",
                    f"Invalid plugin.yaml under {path.parent.name}",
                )
            )
            continue
        owner = manifest.id
        if owner in seen:
            if path.resolve() != seen[owner]:
                rows.append(
                    (owner, "warn", "Duplicate ID ignored. Use distinct package names.")
                )
            continue
        seen[owner] = path.resolve()
        rows.append(_check(settings, manifest, path))
    return rows
