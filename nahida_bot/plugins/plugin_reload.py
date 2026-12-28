"""Private module generations for cooperative, non-consuming Python packages."""

from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING
from uuid import uuid4

from nahida_bot_sdk import Plugin

from nahida_bot.core.exceptions import PluginLoadError

if TYPE_CHECKING:
    from nahida_bot.plugins.manager import PluginRecord
    from nahida_bot.plugins.manifest import PluginManifest


def replacement_source(record: PluginRecord, manifest: PluginManifest) -> Path | None:
    """Pollers, native libraries and exclusive endpoints require a drained start."""
    if (
        not record.instance
        or not manifest.runtimes.gateway
        or manifest.entrypoint != record.manifest.entrypoint
    ):
        return None
    for spec in (record.manifest, manifest):
        permissions = spec.permissions
        if (
            permissions.network.inbound
            or permissions.network.outbound
            or permissions.system.subprocess
            or spec.load_phase == "pre-agent"
        ):
            return None
    path = inspect.getsourcefile(type(record.instance))
    if not path:
        return None
    source = Path(path).resolve()
    if (
        source.suffix != ".py"
        or source.name == "__init__.py"
        or not source.is_relative_to(record.plugin_dir.resolve())
    ):
        return None
    return source


def load_replacement(source: Path, entrypoint: str) -> tuple[ModuleType, type[Plugin]]:
    """Keep the old globals intact. Compile source directly even on same-tick edits."""
    module_name, class_name = entrypoint.rsplit(":", 1)
    package = module_name.rpartition(".")[0]
    name = (package + "." if package else "") + "_nahida_generation_" + uuid4().hex
    spec = importlib.util.spec_from_file_location(name, source)
    if spec is None:
        raise PluginLoadError("Plugin entrypoint cannot be staged")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        exec(compile(source.read_bytes(), str(source), "exec"), module.__dict__)
        plugin_class = getattr(module, class_name, None)
        if not isinstance(plugin_class, type) or not issubclass(plugin_class, Plugin):
            raise PluginLoadError("Invalid replacement plugin class")
        return module, plugin_class
    except BaseException:
        discard_module(module)
        raise


def discard_module(module: ModuleType | None) -> None:
    if module is not None and sys.modules.get(module.__name__) is module:
        del sys.modules[module.__name__]
