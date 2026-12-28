"""M5 lifecycle. The old generation loses routes before its consumers drain."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import structlog
from nahida_bot_sdk.api import BotAPI
from nahida_bot_sdk.plugin import bind_decorated_registrations

from nahida_bot.core.exceptions import PluginLoadError, PluginStateError
from nahida_bot.plugins.catalog import NativeCatalog, fingerprint
from nahida_bot.plugins.manager import PluginManager, PluginRecord, PluginState
from nahida_bot.plugins.manifest import PluginManifest, parse_manifest
from nahida_bot.plugins.native_api import NativeBotAPI, capabilities
from nahida_bot.plugins.plugin_calls import PluginCalls
from nahida_bot.plugins.plugin_reload import (
    discard_module,
    load_replacement,
    replacement_source,
)

logger = structlog.get_logger(__name__)


class NativeLifecycle:
    def __init__(
        self, manager: PluginManager, catalog: NativeCatalog, drain_seconds: float
    ):
        self.manager = manager
        self.catalog = catalog
        self.drain_seconds = drain_seconds
        self._busy: dict[str, asyncio.Task[Any]] = {}
        self._closing = False
        self._leases: dict[str, Any] = {}
        self._modules: dict[str, ModuleType] = {}

    async def change(self, owner: str, method: str, *, reload: bool = False) -> None:
        record = self.manager._require_record(owner)
        if record.restart_required:
            raise PluginStateError("Plugin requires a host restart")
        if owner in self._busy:
            raise PluginStateError("Plugin transition already in progress")
        if self._closing and method not in ("unload", "disable"):
            raise PluginStateError("Plugin manager shutting down")
        task = asyncio.current_task()
        assert task is not None
        self._busy[owner] = task
        try:
            if method == "reload":
                await self._reload(record)
            elif method == "disable":
                if record.state == PluginState.DISABLED:
                    return
                self.manager._require_state(record, PluginState.ENABLED)
                await self._stop(record, True)
            elif method == "unload":
                self.manager._require_state(
                    record, PluginState.ERROR, PluginState.LOADED
                )
                await self._stop(record, False)
            elif method == "load":
                await self._load(record, reload)
            elif method == "enable":
                await self._enable(record, reload)
            else:
                raise PluginStateError("Invalid plugin transition")
        finally:
            self._busy.pop(owner, None)

    def fence(self) -> None:
        """Revoke the complete catalog before waiting on any one producer."""
        if self._closing:
            return
        self._closing = True
        for record in self.manager.list_plugins():
            if isinstance(record.api_bridge, NativeBotAPI):
                record.api_bridge._retire()
            elif (lease := self._leases.get(record.manifest.id)) is not None:
                self.catalog.core.revoke(lease)
        for task in tuple(self._busy.values()):
            if task is not asyncio.current_task():
                task.cancel()

    async def close_admission(self) -> None:
        self.fence()
        pending = {t for t in self._busy.values() if t is not asyncio.current_task()}
        if pending:
            await asyncio.wait(pending, timeout=self.drain_seconds)
        for owner in tuple(self._busy):
            record = self.manager.get_record(owner)
            if record is not None and isinstance(record.api_bridge, NativeBotAPI):
                record.api_bridge._retire()
                record.restart_required = True

    async def _load(self, record: PluginRecord, reload: bool) -> None:
        manager = self.manager
        manager._require_state(
            record, PluginState.FOUND, PluginState.DISABLED, PluginState.UNLOADED
        )
        manifest = record.manifest
        owner = manifest.id
        loaded = False
        try:
            manager._check_admission(manifest)
            root = Path(__file__).resolve().parents[1]
            bundled = record.plugin_dir.resolve().is_relative_to(
                root / "plugins"
            ) or record.plugin_dir.resolve().is_relative_to(root / "channels")
            extensions = NativeBotAPI.extensions(owner, bundled)
            lease = self.catalog.core.prepare(
                owner, manifest.version, capabilities(manifest, extensions)
            )
            record.generation = lease.generation
            self._leases[owner] = lease
            if manifest.runtimes.gateway:
                plugin_class = manager._loader.load(
                    manifest, record.plugin_dir, reload=reload
                )
                loaded = True
                api = NativeBotAPI(
                    manager._create_api(record),
                    PluginCalls(self.catalog, lease),
                    extensions,
                )
                record.api_bridge = api
                # Plugin code does not receive the manifest object consulted
                # by PermissionChecker or used to validate page ownership.
                instance = plugin_class(
                    api=cast(BotAPI, api), manifest=manifest.model_copy(deep=True)
                )
                record.instance = instance
                bind_decorated_registrations(instance, cast(BotAPI, api))
        except BaseException as exc:
            if owner in self._leases:
                await self._cleanup(record, hooks=(), loaded=loaded)
            record.state = PluginState.ERROR
            record.error_message = f"{type(exc).__name__}: plugin preparation failed"
            if isinstance(
                exc,
                (
                    PluginLoadError,
                    asyncio.CancelledError,
                    KeyboardInterrupt,
                    SystemExit,
                ),
            ):
                raise
            raise PluginLoadError(f"Cannot prepare plugin '{owner}'") from exc
        record.state = PluginState.LOADED
        record.error_message = ""
        await manager._publish_plugin_event("PluginLoaded", record)

    async def _enable(self, record: PluginRecord, reload: bool) -> None:
        owner = record.manifest.id
        if record.state != PluginState.LOADED:
            await self._load(record, reload)
        stage = "on_load"
        try:
            api = record.api_bridge
            if isinstance(api, NativeBotAPI):
                await self._hook(record, stage, 60)
                stage = "on_enable"
                await self._hook(record, stage, 60)
                stage = "publish"
                api._commit(record.instance)
            else:
                if record.manifest.runtimes.gateway is not None:
                    raise PluginStateError("Missing native plugin binding")
                core = self.catalog.core
                core.publish(
                    self._leases[owner],
                    core.version,
                    [
                        (
                            "facet",
                            owner,
                            self.catalog.new_ref(),
                            fingerprint(
                                record.manifest.runtimes.model_dump(mode="json")
                            ),
                        )
                    ],
                )
        except BaseException as exc:
            instance = record.instance
            await self._cleanup(record, hooks=("on_disable", "on_unload"))
            record.state = PluginState.ERROR
            record.error_message = f"{type(exc).__name__}: plugin {stage} failed"
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            logger.exception(
                "plugin_manager.catalog_activation_failed", plugin_id=owner, stage=stage
            )
            if instance:
                await self.manager._publish_error_event(
                    instance, stage, record.error_message
                )
            return
        record.state = PluginState.ENABLED
        record.error_message = ""
        await self.manager._publish_plugin_event("PluginEnabled", record)

    async def _hook(self, record: PluginRecord, name: str, timeout: float) -> None:
        if record.instance is None:
            return
        method = getattr(record.instance, name, None)
        if method is None:
            return
        await self._bounded(record, name, method, timeout)

    async def _bounded(
        self,
        record: PluginRecord,
        name: str,
        method: Callable[[], Coroutine[Any, Any, None]],
        timeout: float,
    ) -> None:
        # asyncio.timeout alone cannot bound a coroutine that swallows cancellation.
        task = asyncio.create_task(method(), name=f"{record.manifest.id}:{name}")
        try:
            _, pending = await asyncio.wait({task}, timeout=timeout)
            if pending:
                raise TimeoutError(f"Plugin {name} did not finish")
            task.result()
        except BaseException:
            if not task.done():
                task.cancel()
                task.add_done_callback(
                    lambda t: None if t.cancelled() else t.exception()
                )
                _, pending = await asyncio.wait({task}, timeout=self.drain_seconds)
                if pending:
                    record.restart_required = True
            raise

    async def _cleanup(
        self, record: PluginRecord, *, hooks: tuple[str, ...], loaded: bool = True
    ) -> None:
        owner = record.manifest.id
        api = record.api_bridge
        if record.state == PluginState.ENABLED:
            record.state = PluginState.DISABLED
        lease = self._leases.pop(owner, None)
        if lease is not None:
            self.catalog.core.revoke(lease)
        if isinstance(api, NativeBotAPI):
            api._retire()

        async def finish() -> None:
            manager = self.manager
            if isinstance(api, NativeBotAPI):
                if not await api._calls.drain(self.drain_seconds):
                    record.restart_required = True
            if manager._task_manager is not None:
                if not await manager._task_manager.drain_plugin(
                    owner, self.drain_seconds
                ):
                    record.restart_required = True
            if isinstance(api, NativeBotAPI):
                try:
                    await self._bounded(
                        record,
                        "close_providers",
                        api._routes.close_providers,
                        self.drain_seconds,
                    )
                except (asyncio.CancelledError, Exception):
                    record.restart_required = True
                    logger.exception(
                        "plugin_manager.provider_cleanup_failed", plugin_id=owner
                    )
            for hook in hooks:
                try:
                    await self._hook(record, hook, self.drain_seconds)
                except (asyncio.CancelledError, Exception):
                    logger.exception(
                        "plugin_manager.cleanup_failed", plugin_id=owner, hook=hook
                    )
                    record.restart_required = True
            if record.restart_required:
                record.error_message = "Plugin did not drain; restart required"
                record.state = PluginState.ERROR
                return
            if loaded and record.manifest.runtimes.gateway:
                discard_module(self._modules.pop(owner, None))
                manager._loader.unload(record.manifest)
            record.instance = None
            record.api_bridge = None

        task = asyncio.create_task(finish(), name=f"retire:{owner}")
        interrupted = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                interrupted = True
        task.result()
        if interrupted:
            record.state = PluginState.ERROR
            raise asyncio.CancelledError

    async def _stop(self, record: PluginRecord, active: bool) -> None:
        hooks = ("on_disable", "on_unload") if active else ("on_unload",)
        await self._cleanup(record, hooks=hooks)
        if record.restart_required:
            raise PluginStateError(record.error_message)
        record.state = PluginState.DISABLED if active else PluginState.UNLOADED
        await self.manager._publish_plugin_event(
            "PluginDisabled" if active else "PluginUnloaded", record
        )

    async def _reload(self, record: PluginRecord) -> None:
        owner = record.manifest.id
        # Validate replacement identity before interrupting a working consumer.
        manifest = parse_manifest(record.plugin_dir / "plugin.yaml")
        if manifest.id != owner:
            raise PluginLoadError("Plugin ID changed during reload")
        self.manager._check_admission(manifest)
        prior = record.state
        if prior == PluginState.ENABLED:
            source = replacement_source(record, manifest)
            if source:
                await self._replace(record, manifest, source)
                return
        if prior in (PluginState.LOADED, PluginState.ENABLED, PluginState.ERROR):
            await self._stop(record, prior == PluginState.ENABLED)
        record.manifest = manifest
        record.configured_enabled = manifest.enabled
        record.state = PluginState.FOUND if manifest.enabled else PluginState.DISABLED
        if record.config_overrides is not None:
            self.manager.apply_config(owner, record.config_overrides)
        if prior in (PluginState.ENABLED, PluginState.ERROR):
            await self._enable(record, True)
        elif prior == PluginState.LOADED:
            await self._load(record, True)

    async def _replace(
        self, record: PluginRecord, manifest: PluginManifest, source: Path
    ) -> None:
        """Stage in a sibling module before withdrawing the current owner."""
        owner = manifest.id
        overrides = dict(record.config_overrides or {})
        enabled = overrides.pop("enabled", manifest.enabled)
        manifest = manifest.model_copy(
            update={"config": {**manifest.config, **overrides}}
        )
        candidate = PluginRecord(
            manifest,
            record.plugin_dir,
            configured_enabled=enabled,
            config_overrides=record.config_overrides,
        )
        previous = record.api_bridge
        assert isinstance(previous, NativeBotAPI)
        extensions = previous._extensions
        lease = self.catalog.core.prepare(
            owner, manifest.version, capabilities(manifest, extensions)
        )
        activating = False
        module = None
        api = None
        try:
            module, cls = load_replacement(source, manifest.entrypoint)
            api = NativeBotAPI(
                self.manager._create_api(candidate),
                PluginCalls(self.catalog, lease),
                extensions,
            )
            candidate.api_bridge = api
            candidate.instance = cls(
                api=cast(BotAPI, api), manifest=manifest.model_copy(deep=True)
            )
            bind_decorated_registrations(candidate.instance, cast(BotAPI, api))
            await self._hook(candidate, "on_load", 60)
            await self._hook(candidate, "on_enable", 60)
            api._routes.validate_replacement()
            if self._closing:
                raise PluginStateError("Plugin manager shutting down")
            await self._stop(record, True)
            if self._closing:
                raise PluginStateError("Plugin manager shutting down")
            self.manager._loader.adopt_generation(manifest, record.plugin_dir)
            activating = True
            api._commit(candidate.instance)
        except BaseException as exc:
            self.catalog.core.revoke(lease)
            if api:
                api._retire()
                if not await api._calls.drain(self.drain_seconds):
                    candidate.restart_required = True
            # Candidate tasks only become owned after the previous owner
            # drained. Never cancel a healthy old timer on failed preparation.
            tasks = self.manager._task_manager
            if (
                activating
                and tasks is not None
                and not await tasks.drain_plugin(owner, self.drain_seconds)
            ):
                candidate.restart_required = True
            for name in ("on_disable", "on_unload"):
                try:
                    await self._hook(candidate, name, self.drain_seconds)
                except (asyncio.CancelledError, Exception):
                    candidate.restart_required = True
            if candidate.restart_required:
                record.restart_required = True
            if record.state == PluginState.DISABLED:
                self.manager._loader.unload(manifest)
            discard_module(module)
            if isinstance(
                exc,
                (
                    asyncio.CancelledError,
                    PluginStateError,
                    KeyboardInterrupt,
                    SystemExit,
                ),
            ):
                raise
            raise PluginLoadError(
                f"Failed to prepare replacement for '{owner}'"
            ) from exc
        self._leases[owner] = lease
        self._modules[owner] = module
        record.generation = lease.generation
        record.api_bridge = api
        record.manifest = manifest
        record.configured_enabled = enabled
        record.instance = candidate.instance
        record.state = PluginState.ENABLED
        record.error_message = ""
        await self.manager._publish_plugin_event("PluginEnabled", record)
