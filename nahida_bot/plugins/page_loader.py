"""Shared validated reader for sandboxed plugin HTML pages."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from nahida_bot.plugins.manager import PluginState

MAX_PLUGIN_PAGE_BYTES = 1024 * 1024


@dataclass(slots=True, frozen=True)
class PluginPageLoadError(Exception):
    """Structured error raised when a declared plugin page cannot be served."""

    status_code: int
    detail: str

    def __str__(self) -> str:
        return self.detail


def load_plugin_page_document(
    manager: Any,
    plugin_id: str,
    page_id: str,
    *,
    allowed_targets: Collection[str] | None = None,
) -> dict[str, str]:
    """Resolve and read one declared UTF-8 HTML page from an enabled plugin."""
    if manager is None:
        raise PluginPageLoadError(503, "Plugin manager not initialized")

    record = manager.get_record(plugin_id)
    if record is None:
        raise PluginPageLoadError(404, "Plugin not found")
    if record.state != PluginState.ENABLED:
        raise PluginPageLoadError(409, "Plugin is not enabled")

    page = next(
        (item for item in record.manifest.contributes.pages if item.id == page_id),
        None,
    )
    if page is None:
        raise PluginPageLoadError(404, "Plugin page not found")
    if allowed_targets is not None and page.target not in allowed_targets:
        raise PluginPageLoadError(
            403, f"Plugin page target {page.target} is not allowed"
        )

    try:
        plugin_root = record.plugin_dir.resolve()
        candidate = (plugin_root / page.entry).resolve()
        candidate.relative_to(plugin_root)
    except ValueError:
        raise PluginPageLoadError(400, "Plugin page escapes plugin root") from None
    except (OSError, RuntimeError) as exc:
        raise PluginPageLoadError(404, "Plugin page entry not found") from exc

    if candidate.suffix.lower() != ".html" or not candidate.is_file():
        raise PluginPageLoadError(404, "Plugin page entry not found")
    try:
        with candidate.open("rb") as stream:
            data = stream.read(MAX_PLUGIN_PAGE_BYTES + 1)
    except OSError as exc:
        raise PluginPageLoadError(404, "Plugin page entry not found") from exc
    if len(data) > MAX_PLUGIN_PAGE_BYTES:
        raise PluginPageLoadError(413, "Plugin page exceeds 1 MiB")

    try:
        html = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PluginPageLoadError(400, "Plugin page must be UTF-8") from exc

    return {
        "plugin_id": record.manifest.id,
        "plugin_name": record.manifest.name,
        "page_id": page.id,
        "target": page.target,
        "title": page.title or page.id,
        "html": html,
    }
