"""Private module generations for cooperative, non-consuming Python packages."""

from __future__ import annotations

import builtins
import importlib.util
import inspect
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any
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


class _Generation:
    """Private source modules for one candidate. Leave process-wide imports alone."""

    def __init__(self, root: Path, package: str):
        self.root = root
        self.package = package
        self.prefix = "_nahida_generation_" + uuid4().hex
        self.modules: dict[str, ModuleType] = {}

    def _source(self, name: str) -> Path | None:
        parts = name.split(".")
        if not all(p.isidentifier() for p in parts):
            return None
        path = self.root.joinpath(*parts)
        for source in (path / "__init__.py", path.with_suffix(".py")):
            if source.is_file() and source.resolve().is_relative_to(self.root):
                return source
        return None

    def _load(self, local: str, source: Path) -> ModuleType:
        if local in self.modules:
            return self.modules[local]
        parent, _, child = local.rpartition(".")
        if parent and (init := self._source(parent)):
            parent_module = self._load(parent, init)
            if local in self.modules:  # package initialization imported its child
                return self.modules[local]
        else:
            parent_module = None
        name = self.prefix + "." + local
        spec = importlib.util.spec_from_file_location(name, source)
        if spec is None:
            raise PluginLoadError("Plugin source cannot be staged")
        module = importlib.util.module_from_spec(spec)
        self.modules[local] = sys.modules[name] = module
        namespace = vars(module)
        namespace["__builtins__"] = dict(vars(builtins), __import__=self._import)
        namespace["__nahida_generation__"] = self
        try:
            # Recompile even when the mtime and length did not change.
            exec(compile(source.read_bytes(), str(source), "exec"), namespace)
        except BaseException:
            del self.modules[local]
            sys.modules.pop(name, None)
            raise
        if parent_module is not None:
            setattr(parent_module, child, module)
        return module

    def _import(
        self,
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        # Resolve local absolute imports and package-relative imports in the
        # same generation. SDK, host and third-party imports keep their identity.
        if level:
            current = (globals or {}).get("__package__", "")
            qualified = importlib.util.resolve_name("." * level + name, current)
            local = qualified.removeprefix(self.prefix + ".")
            if qualified == self.prefix:
                local = ""
        elif self.package:
            if not fromlist or not name.startswith(self.package + "."):
                return builtins.__import__(name, globals, locals, fromlist, level)
            local = name.removeprefix(self.package + ".")
        else:
            local = name
        source = self._source(local)
        if source is not None:
            module = self._load(local, source)
        elif level and not local:
            module = self.modules.setdefault("", ModuleType(self.prefix))
        else:
            # A removed helper may still be cached by the public entry module.
            cached = getattr(sys.modules.get(name), "__file__", None)
            if cached and Path(cached).resolve().is_relative_to(self.root):
                raise ModuleNotFoundError(
                    f"Local plugin module {name} is no longer present"
                )
            return builtins.__import__(name, globals, locals, fromlist, level)
        if not fromlist:
            return self.modules[local.split(".")[0]]
        for child in fromlist:
            if child == "*" or hasattr(module, child):
                continue
            target = f"{local}.{child}" if local else child
            if location := self._source(target):
                setattr(module, child, self._load(target, location))
        return module

    def discard(self) -> None:
        for module in self.modules.values():
            if sys.modules.get(module.__name__) is module:
                del sys.modules[module.__name__]
        self.modules.clear()


def load_replacement(
    source: Path,
    entrypoint: str,
    plugin_dir: Path,
) -> tuple[ModuleType, type[Plugin]]:
    module_name, class_name = entrypoint.rsplit(":", 1)
    root = plugin_dir.resolve()
    local = ".".join(source.relative_to(root).with_suffix("").parts)
    package = module_name.removesuffix(local).rstrip(".")
    generation = _Generation(root, package)
    try:
        module = generation._load(local, source)
        plugin_class = getattr(module, class_name, None)
        if not isinstance(plugin_class, type) or not issubclass(plugin_class, Plugin):
            raise PluginLoadError("Invalid replacement plugin class")
        return module, plugin_class
    except BaseException:
        generation.discard()
        raise


def discard_module(module: ModuleType | None) -> None:
    if module is not None:
        vars(module)["__nahida_generation__"].discard()
