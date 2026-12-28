"""One native route table and Python-owned callback references for a bot instance.

A view may materialize a descriptor only after Rust selects its reference.
All mutations are synchronous on the application loop. No live Python mapping
is consulted to decide ownership, conflicts or the current generation.
"""

from __future__ import annotations

import hashlib
import importlib
import itertools
import json
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from types import ModuleType
from typing import Any


def require_plugin_native() -> ModuleType:
    try:
        native = importlib.import_module("nahida_exec_native")
    except ImportError as exc:
        raise RuntimeError("Rust plugin catalog requires the M5 host or wheel") from exc
    catalog = getattr(native, "PluginCatalog", None)
    required = (
        "prepare",
        "publish",
        "lookup",
        "entries",
        "revoke",
        "active",
        "open_call",
        "check",
        "check_call",
        "check_context",
        "check_preparing",
        "cancel_call",
        "close_call",
    )
    if (
        getattr(native, "PLUGIN_API_VERSION", None) != 1
        or not callable(catalog)
        or not all(callable(getattr(catalog, method, None)) for method in required)
    ):
        raise RuntimeError("Incompatible M5 plugin API; rebuild the host or wheel")
    return native


def fingerprint(*metadata: Any) -> bytes:
    """Only immutable declaration metadata crosses the binding as a digest."""
    encoded = json.dumps(
        metadata, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()
    if len(encoded) > 1_048_576:
        raise ValueError("Plugin declaration exceeds 1 MiB")
    return hashlib.sha256(encoded).digest()


type Declaration = tuple[str, str, int, bytes]


@dataclass(frozen=True, slots=True)
class Route:
    kind: str
    name: str
    ref: int
    digest: bytes
    raw: Any
    aliases: tuple[str, ...] = ()

    def declarations(self) -> Iterator[Declaration]:
        for name in (self.name, *self.aliases):
            yield self.kind, name, self.ref, self.digest


class NativeCatalog:
    """The core also owns host-created entries such as the Desktop transport."""

    HOST = "host.runtime"

    def __init__(self) -> None:
        self.core = require_plugin_native().PluginCatalog()
        self._refs = itertools.count(1)
        self._objects: dict[int, Any] = {}
        self._host: Any = None
        self._host_routes: dict[tuple[str, str], Route] = {}
        self._publishing = False

    def view(self, kind: str) -> CatalogView:
        return CatalogView(self, kind)

    @contextmanager
    def publishing(self) -> Iterator[None]:
        if self._publishing:
            raise RuntimeError("Reentrant plugin catalog mutation")
        self._publishing = True
        try:
            yield
        finally:
            self._publishing = False

    def new_ref(self) -> int:
        return next(self._refs)

    def attach(self, ref: int, value: Any) -> None:
        if ref in self._objects:
            raise RuntimeError("Callback reference already bound")
        self._objects[ref] = value

    def discard(self, ref: int) -> None:
        self._objects.pop(ref, None)

    def reference(self, kind: str, name: str) -> int:
        try:
            result = self.core.lookup(kind, name)
        except ValueError:
            # Malformed incoming names have no route. Publication still fails.
            return 0
        return result[2] if result is not None else 0

    def resolve(self, kind: str, name: str) -> Any:
        ref = self.reference(kind, name)
        if not ref:
            raise KeyError(name)
        return self._objects[ref]

    def change_host(self, kind: str, name: str, value: Any | None) -> None:
        """Trusted application writes only. Never unregister a plugin's route."""
        with self.publishing():
            key = kind, name
            routes = self._host_routes.copy()
            previous = routes.pop(key, None)
            if value is None and not previous:
                raise KeyError(name)
            if self._host is None:
                self._host = self.core.prepare(self.HOST, "1", [])
            if value is not None:
                routes[key] = Route(
                    kind, name, self.new_ref(), fingerprint(kind, name), value
                )
            entries = [d for route in routes.values() for d in route.declarations()]
            self.core.publish(self._host, self.core.version, entries)
            if previous:
                self.discard(previous.ref)
            if value is not None:
                self.attach(routes[key].ref, value)
            self._host_routes = routes

    def close_host(self) -> None:
        if self._host is not None:
            self.core.revoke(self._host)
            for route in self._host_routes.values():
                self.discard(route.ref)
            self._host_routes.clear()
            self._host = None

    @property
    def snapshot(self) -> dict[str, int]:
        return {**self.core.snapshot, "objects": len(self._objects)}


class CatalogView(MutableMapping[str, Any]):
    """Mapping interface for code that predates the Rust directory."""

    def __init__(self, catalog: NativeCatalog, kind: str):
        self.catalog = catalog
        self.kind = kind

    def __getitem__(self, name: str) -> Any:
        return self.catalog.resolve(self.kind, name)

    def __setitem__(self, name: str, value: Any) -> None:
        self.catalog.change_host(self.kind, name, value)

    def __delitem__(self, name: str) -> None:
        self.catalog.change_host(self.kind, name, None)

    def __iter__(self) -> Iterator[str]:
        # Stable registration order is observable in tool definitions.
        rows = sorted(self.catalog.core.entries(self.kind), key=lambda row: row[3])
        return iter(row[0] for row in rows)

    def __len__(self) -> int:
        return len(self.catalog.core.entries(self.kind))

    def generation(self, name: str) -> int:
        return self.catalog.reference(self.kind, name)
