"""Main application container."""

from __future__ import annotations

import asyncio
import importlib
import signal
import sys
from contextlib import suppress
from functools import partial
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

import structlog

from nahida_bot.agent.media.cache import MediaCache
from nahida_bot.core.chat_mute import ChatMuteService
from nahida_bot.agent.media.store import MediaStore
from nahida_bot.agent.metrics import MetricsCollector
from nahida_bot.core.channel_registry import ChannelRegistry
from nahida_bot.core.config import Settings, load_settings_auto
from nahida_bot.core.events import (
    AppInitializing,
    AppLifecyclePayload,
    AppStarted,
    AppStopped,
    AppStopping,
    EventBus,
    EventContext,
)
from nahida_bot.core.exceptions import ApplicationError, StartupError
from nahida_bot.core.logging import configure_logging
from nahida_bot.core.performance.events import capture
from nahida_bot.core.performance.monitor import PerformanceMonitor
from nahida_bot.core.router import MessageRouter, RouterConfig
from nahida_bot.core.tasks import TaskManager
from nahida_bot.core.task_runtime.postprocess import PostprocessQueue
from nahida_bot.core.task_runtime.native_lane import require_native
from nahida_bot.db.repositories.coordination import CoordinationStore
from nahida_bot.core.process_supervisor import ProcessSupervisor
from nahida_bot.core.exec_runner import ExecRunner
from nahida_bot.plugins.commands import CommandMatcher

if TYPE_CHECKING:
    from nahida_bot.agent.loop import AgentLoop
    from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
    from nahida_bot.agent.providers import ModelCapabilities, ChatProvider
    from nahida_bot.agent.providers.manager import ProviderManager
    from nahida_bot.agent.providers.router import ModelRouter
    from nahida_bot.core.session_runner import SessionRunner
    from nahida_bot.db.engine import DatabaseEngine
    from nahida_bot.db.repositories.sqlite_message_delivery_repo import (
        SQLiteMessageDeliveryStore,
    )
    from nahida_bot.plugins.manager import PluginManager
    from nahida_bot.scheduler.service import SchedulerService
    from nahida_bot.workspace.manager import WorkspaceManager
    from nahida_bot.agent.orchestration import AgentOrchestrator
    from nahida_bot.agent.usage import UsageRecorder
    from nahida_bot.gateway.app import WebAPIApp
    from nahida_bot.gateway.services.webhost import WebHostService

logger = structlog.get_logger(__name__)


ShutdownMode = Literal["drain", "abort"]


class Application:
    """Main application container and lifecycle manager."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        config_yaml_path: str | None = None,
    ) -> None:
        """Initialize the application.

        Args:
            settings: Application settings. If None, will be loaded automatically.
            config_yaml_path: Path to the YAML config file the settings were loaded
                from. Used by the config service to read/write the correct file.
        """
        self.settings = settings or load_settings_auto()
        self._config_yaml_path = config_yaml_path
        configure_logging(
            debug=self.settings.debug,
            log_level=self.settings.log_level,
            log_json=self.settings.log_json,
            log_file=self.settings.log_file,
            log_file_level=self.settings.log_file_level,
            log_file_json=self.settings.log_file_json,
            log_file_max_bytes=self.settings.log_file_max_bytes,
            log_file_backup_count=self.settings.log_file_backup_count,
            dependency_log_level=self.settings.dependency_log_level,
            logger_levels=self.settings.logger_levels,
        )
        self._initialized = False
        self._started = False
        self._started_at: datetime | None = None
        self._shutdown_event: asyncio.Event | None = None
        self._shutdown_abort_event: asyncio.Event | None = None
        self._shutdown_mode: ShutdownMode = "drain"
        self.event_bus = EventBus(
            EventContext(app=self, settings=self.settings, logger=logger)
        )
        self.channel_registry = ChannelRegistry()
        self.exec_runner = ExecRunner(config=self.settings.execution)
        self.performance = PerformanceMonitor(
            self.settings, lambda: self.exec_runner.admission.snapshot
        )
        self.plugin_manager: PluginManager | None = None
        self.message_router: MessageRouter | None = None
        self.agent_loop: AgentLoop | None = None
        self.memory_store: SQLiteMemoryStore | None = None
        self.workspace_manager: WorkspaceManager | None = None
        self._db_engine: DatabaseEngine | None = None
        self.coordination_store: CoordinationStore | None = None
        self._coordinator_native: Any = None
        self.message_delivery_store: SQLiteMessageDeliveryStore | None = None
        self.chat_metadata_store: Any | None = None
        self._provider_manager: ProviderManager | None = None
        self._model_router: ModelRouter | None = None
        self._memory_embedding_provider: Any | None = None
        self._memory_vector_index: Any | None = None
        self._identity_store: Any | None = None
        self._identity_resolver: Any | None = None
        # Phase A action-authorization gate (privileged tool calls). None until
        # identity storage is initialized; policy is independent of identity.enabled.
        self._authorization_gate: Any | None = None
        self._providers_to_close: list[object] = []  # ChatProvider instances
        self.session_runner: SessionRunner | None = None
        self.scheduler_service: SchedulerService | None = None
        self.orchestration_service: AgentOrchestrator | None = None
        self.webapi_service: WebAPIApp | None = None
        self.desktop_announcement_service: Any | None = None
        self.desktop_control_service: Any | None = None
        self.desktop_surface_service: Any | None = None
        self.plugin_runtime_service: Any | None = None
        from nahida_bot.gateway.services.webhost import WebHostService

        self.webhost_service: WebHostService = WebHostService()
        self._usage_ledger: UsageRecorder | None = None
        cache_dir = Path(self.settings.db_path).parent / "media_cache"
        self._media_store: MediaStore | None = MediaStore(
            MediaCache(
                cache_dir,
                ttl_seconds=self.settings.multimodal.media_cache_ttl_seconds,
            )
        )
        self.speech_service: Any | None = None
        self.speech_artifact_store: Any | None = None
        # Agent-loop observability. Wired into AgentLoop so every run gets a
        # non-empty trace_id and terminal-outcome counters (repair Phase 0).
        self._metrics: MetricsCollector = MetricsCollector()
        self.temp_file_service: Any | None = None
        self.task_manager = TaskManager()
        consolidation = self.settings.memory.consolidation
        self.memory_postprocessor = (
            PostprocessQueue(
                max_pending=consolidation.max_pending,
                max_pending_bytes=consolidation.max_pending_bytes,
            )
            if consolidation.background_enabled
            else None
        )
        self.process_supervisor: ProcessSupervisor | None = None

        logger.debug(
            "application.instance_created",
            app_name=self.settings.app_name,
            debug=self.settings.debug,
        )

    async def initialize(self) -> None:
        """Initialize application components."""
        # Pre-agent plugins may spawn work before Application.start().
        with capture(self.performance.sink):
            await self._initialize()

    async def _initialize(self) -> None:
        if self._initialized:
            logger.warning("application.already_initialized")
            return

        try:
            # Resolve the complete binding before enabling any plugin or process.
            if self.settings.agent_runtime.loop_backend == "rust":
                from nahida_bot.agent.control import require_agent_native

                require_agent_native()
            if self.settings.agent_runtime.plugin_backend == "rust":
                from nahida_bot.plugins.catalog import require_plugin_native

                require_plugin_native()
            if self.settings.agent_runtime.coordination_backend == "rust":
                self._coordinator_native = require_native()
                self.channel_registry.delivery_permits = (
                    self._coordinator_native.PermitPool(
                        self.settings.agent_runtime.max_tool_invocations
                    )
                )
            logger.info(
                "application.initializing",
                app_name=self.settings.app_name,
                debug=self.settings.debug,
            )
            result = await self.event_bus.publish(
                AppInitializing(
                    payload=AppLifecyclePayload(
                        app_name=self.settings.app_name,
                        debug=self.settings.debug,
                    ),
                    source="core.app.initialize",
                )
            )
            if result.failures:
                details = "; ".join(
                    f"{f.handler_name}: {f.error}" for f in result.failures
                )
                raise StartupError(
                    f"Lifecycle handler(s) failed during init: {details}"
                )

            # Start the process supervisor BEFORE any channel/plugin enables so
            # that infrastructure (SSH tunnels, frpc, …) is up before channels
            # that depend on it connect. It is stopped last during shutdown.
            self.process_supervisor = ProcessSupervisor(
                self.settings.processes, self.event_bus
            )
            try:
                await self.process_supervisor.start()
            except Exception as exc:
                raise StartupError(
                    f"Failed to start process supervisor: {exc}"
                ) from exc

            # Initialize plugin manager early so pre-agent plugins can register
            # provider types before ProviderManager is built.
            from nahida_bot.core.temp_files import ManagedTempFileService
            from nahida_bot.plugins.manager import PluginManager
            from nahida_bot.plugins.tool_executor import RegistryToolExecutor

            self.temp_file_service = ManagedTempFileService(
                Path(self.settings.db_path).parent / "plugin_temp"
            )
            self.plugin_manager = PluginManager(
                event_bus=self.event_bus,
                plugin_backend=self.settings.agent_runtime.plugin_backend,
                trusted_plugin_ids=self.settings.agent_runtime.trusted_plugin_ids,
                plugin_drain_seconds=self.settings.agent_runtime.plugin_drain_seconds,
                exec_runner=self.exec_runner,
                channel_registry=self.channel_registry,
                webhost_service=self.webhost_service,
                task_manager=self.task_manager,
                temp_file_service=self.temp_file_service,
                memory_soft_scope=self.settings.memory.retrieval.soft_scope,
                memory_cross_chat_enabled=(
                    self.settings.memory.retrieval.cross_chat_enabled
                ),
                memory_cross_chat_weights=dict(
                    self.settings.memory.retrieval.cross_chat_weights
                ),
            )
            # Dedicated exec venv must exist before plugins register tools (the
            # exec tool description depends on whether separation is enabled).
            self._init_exec_environment()

            await self._discover_plugins()
            self._inject_plugin_configs()

            # Import built-in provider modules before runtime provider plugins
            # run, so type-key conflicts with built-ins are caught consistently.
            importlib.import_module("nahida_bot.agent.providers")

            await self._open_database()
            await self.plugin_manager.load_all(phase="pre-agent")
            await self.plugin_manager.enable_all(phase="pre-agent")

            # Initialize database, memory, and agent subsystems
            await self._init_agent_subsystem()
            self._init_workspace_subsystem()

            await self._init_speech()

            self.plugin_manager.set_runtime_services(
                workspace_manager=self.workspace_manager,
                memory_store=self.memory_store,
                message_delivery_store=self.message_delivery_store,
                plugin_data_repo=self._plugin_data_repo,
                plugin_secret_repo=self._plugin_secret_repo,
                provider_manager=self._provider_manager,
                model_router=self._model_router,
                orchestration_service=self.orchestration_service,
                task_manager=self.task_manager,
                document_store_manager=self.document_store_manager,
                chat_metadata_store=self.chat_metadata_store,
                temp_file_service=self.temp_file_service,
                speech_service=self.speech_service,
            )
            if self.agent_loop is not None:
                self.agent_loop.tool_executor = RegistryToolExecutor(
                    self.plugin_manager.tool_registry,
                    exec_runner=self.exec_runner,
                    permit_pool=self._coordinator_native.PermitPool(
                        self.settings.agent_runtime.max_tool_invocations
                    )
                    if self._coordinator_native
                    else None,
                    wait_permit_pool=self._coordinator_native.PermitPool(
                        self.settings.agent_runtime.max_session_tasks
                    )
                    if self._coordinator_native
                    else None,
                    coordination_store=self.coordination_store
                    if self._coordinator_native
                    else None,
                    timeout_overrides=self.settings.agent.tool_timeout_overrides,
                )

            # Initialize scheduler
            self._init_scheduler()
            if self._coordinator_native:
                # A control command must not wait for a slot held by the tool
                # or outbound operation it is trying to stop.
                self.plugin_manager.command_registry.permits = (
                    self._coordinator_native.PermitPool(
                        self.settings.agent_runtime.max_session_tasks
                    )
                )
            self.plugin_manager.set_runtime_services(
                workspace_manager=self.workspace_manager,
                memory_store=self.memory_store,
                message_delivery_store=self.message_delivery_store,
                plugin_data_repo=self._plugin_data_repo,
                plugin_secret_repo=self._plugin_secret_repo,
                provider_manager=self._provider_manager,
                model_router=self._model_router,
                scheduler_service=self.scheduler_service,
                orchestration_service=self.orchestration_service,
                task_manager=self.task_manager,
                chat_metadata_store=self.chat_metadata_store,
                temp_file_service=self.temp_file_service,
            )

            # Initialize webapi
            self._init_webapi()

            # Wire usage recorder to DB (both are now initialized)
            if self._usage_ledger is not None and self._db_engine is not None:
                await self._usage_ledger.load_from_db(self._db_engine)
                # Inject into every provider — usage is a provider concern
                if self._provider_manager is not None:
                    for slot in self._provider_manager.slots:
                        slot.provider.usage_recorder = self._usage_ledger

            self._initialized = True
        except Exception as e:
            logger.exception(
                "application.initialize_failed",
                app_name=self.settings.app_name,
            )
            raise StartupError(f"Failed to initialize application: {e}") from e

    async def _open_database(self) -> None:
        """Recover dispatch evidence before any plugin can admit work."""
        from nahida_bot.db.engine import DatabaseEngine

        if self._db_engine is not None:
            return
        db_path = self.settings.db_path
        engine = DatabaseEngine(db_path)
        self._db_engine = engine
        await engine.initialize()
        # A rollback changes the scheduler, not evidence about already-issued
        # actions. Keep the effect fence for databases previously run with M4.
        if self._coordinator_native or await engine.fetch_one(
            "SELECT 1 FROM coordination_effects UNION ALL SELECT 1 FROM coordination_active_children LIMIT 1"
        ):
            self.coordination_store = CoordinationStore(engine)
            recovered = await self.coordination_store.recover_pending()
            self.channel_registry.coordination_store = self.coordination_store
            if recovered:
                logger.warning("coordination.unconfirmed_effects", count=recovered)
        self.task_manager.coordination_store = self.coordination_store
        if self._coordinator_native:
            self.task_manager.permits = self._coordinator_native.PermitPool(
                self.settings.agent_runtime.max_session_tasks
            )

    async def _init_agent_subsystem(self) -> None:
        """Create ProviderManager, AgentLoop, and MemoryStore."""
        from nahida_bot.agent.context import ContextBuilder
        from nahida_bot.agent.context import build_context_budget
        from nahida_bot.agent.loop import AgentLoop
        from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore
        from nahida_bot.agent.providers import create_provider
        from nahida_bot.agent.providers.manager import ProviderManager, ProviderSlot
        from nahida_bot.db.repositories.sqlite_message_delivery_repo import (
            SQLiteMessageDeliveryStore,
        )
        from nahida_bot.db.repositories.sqlite_plugin_data_repo import (
            SQLitePluginDataRepository,
        )
        from nahida_bot.db.repositories.sqlite_plugin_secret_repo import (
            SQLitePluginSecretRepository,
        )
        from nahida_bot.db.repositories.sqlite_provider_credential_repo import (
            SQLiteProviderCredentialRepository,
        )

        await self._open_database()
        engine = self._db_engine
        assert engine is not None
        db_path = self.settings.db_path
        self.memory_store = SQLiteMemoryStore(engine)
        self.message_delivery_store = SQLiteMessageDeliveryStore(engine)
        self._plugin_data_repo = SQLitePluginDataRepository(engine)
        self._plugin_secret_repo = SQLitePluginSecretRepository(engine)
        self._provider_credential_repo = SQLiteProviderCredentialRepository(engine)
        from nahida_bot.db.repositories.sqlite_chat_metadata_repo import (
            SQLiteChatMetadataRepository,
        )

        self.chat_metadata_store = SQLiteChatMetadataRepository(engine)

        # Canonical agent-run ledger (Phase 1). Always constructed; only handed
        # to the agent loop when agent_runtime.canonical_ledger_enabled is true.
        from nahida_bot.db.repositories.sqlite_agent_run_repo import (
            SQLiteAgentRunStore,
        )

        self._agent_run_store = SQLiteAgentRunStore(engine)

        # Document store manager — reusable collection storage for KB and plugins.
        # Issue #26 split layout: a configured knowledge_base.storage_dir moves
        # every collection into its own SQLite file under that directory;
        # empty/absent keeps the legacy layout (KB tables in the main db).
        from nahida_bot.agent.storage.manager import DocumentStoreManager

        kb_settings = getattr(self.settings, "knowledge_base", None)
        kb_storage_dir = (
            str(kb_settings.get("storage_dir", "") or "").strip()
            if isinstance(kb_settings, dict)
            else ""
        )
        self.document_store_manager = DocumentStoreManager(
            engine,
            storage_dir=kb_storage_dir or None,
        )
        if kb_storage_dir:
            logger.info(
                "application.kb_storage_split",
                storage_dir=kb_storage_dir,
            )

        logger.info("application.memory_initialized", db_path=db_path)

        # Identity (issue #7, Phase 0+1) — resolver + config-seeded links.
        from nahida_bot.identity import (
            AccountKey,
            AccountLink,
            AuthorizationGate,
            ChatDomainIndex,
            IdentityResolver,
            Person,
            SQLiteIdentityStore,
        )

        identity_store = SQLiteIdentityStore(engine)
        identity_cfg = self.settings.identity
        if identity_cfg.enabled:
            for person_seed in identity_cfg.people:
                await identity_store.upsert_person(
                    Person(
                        person_id=person_seed.person_id,
                        display_name=person_seed.display_name,
                    )
                )
                for account in person_seed.accounts:
                    await identity_store.upsert_account_link(
                        AccountLink(
                            account_key=str(
                                AccountKey.from_parts(
                                    account.channel, account.platform_account_id
                                )
                            ),
                            person_id=person_seed.person_id,
                            channel=account.channel,
                            account_type=account.account_type,
                            platform_account_id=account.platform_account_id,
                            label=account.label,
                            verification="config_seed",
                        )
                    )
        self._identity_store = identity_store
        self._identity_resolver = IdentityResolver(
            identity_store, enabled=identity_cfg.enabled
        )
        # Action policy is independent of identity.enabled. Admins and chat
        # domains are owned by the authorization configuration.
        authorization_cfg = self.settings.authorization
        self._authorization_gate = AuthorizationGate(
            frozenset(authorization_cfg.admins),
            domains=ChatDomainIndex(authorization_cfg.chat_domains),
            policy=authorization_cfg,
        )
        logger.info(
            "authorization.configured",
            mode=authorization_cfg.mode,
            account_overrides=len(authorization_cfg.accounts),
            chat_overrides=len(authorization_cfg.chats),
        )
        if any(
            mode != "standard"
            for mode in (
                authorization_cfg.mode,
                *authorization_cfg.accounts.values(),
                *authorization_cfg.chats.values(),
            )
        ):
            logger.warning(
                "authorization.host_execution_enabled",
                message="Relaxed/unsafe tools run with the bot OS account; no sandbox.",
            )

        from nahida_bot.plugins.catalog_routes import ProviderProxy

        # Build providers from config
        slots: list[ProviderSlot] = []
        plugin_factories: dict[str, dict[str, Callable[[], ChatProvider]]] = {}
        providers_cfg = self.settings.providers

        for pid, cfg in providers_cfg.items():
            model_entries = _provider_model_entries(cfg.models)
            # Codex providers authenticate via OAuth tokens stored in SQLite,
            # not via an api_key in config — so skip the api_key gate for them.
            requires_api_key = cfg.type != "codex"
            api_key = cfg.api_key
            if requires_api_key:
                credential = await self._provider_credential_repo.get(pid)
                if credential is not None and credential.auth_method == "api_key":
                    api_key = credential.secret
            if (requires_api_key and not api_key) or not model_entries:
                logger.warning(
                    "application.provider_skipped",
                    provider_id=pid,
                    reason="missing api_key or models",
                )
                continue

            default_model = model_entries[0][0]
            available_models = [name for name, _, _ in model_entries]
            capabilities_by_model = {
                name: _model_capabilities_from_config(raw)
                for name, raw, _ in model_entries
            }
            if cfg.type == "anthropic" and bool(getattr(cfg, "context_1m", False)):
                capabilities_by_model = {
                    name: _with_context_1m_capability(capabilities)
                    for name, capabilities in capabilities_by_model.items()
                }
            tags_by_model = {name: tags for name, _, tags in model_entries if tags}
            provider_kwargs: dict[str, object] = {
                "base_url": cfg.base_url,
                "api_key": api_key,
                "model": default_model,
            }
            merge_flag = getattr(cfg, "merge_system_messages", None)
            if merge_flag is not None:
                provider_kwargs["merge_system_messages"] = merge_flag
            if cfg.type == "deepseek":
                thinking_enabled = getattr(cfg, "thinking_enabled", None)
                if thinking_enabled is not None:
                    provider_kwargs["thinking_enabled"] = thinking_enabled
            for extra_field in (
                "max_tokens",
                "max_output_tokens",
                "store_responses",
                "use_previous_response_id",
                "stream_responses",
                "websocket_responses",
                "websocket_fallback",
                "reasoning_effort",
                "context_1m",
                "anthropic_beta_headers",
                "built_in_tools",
            ):
                value = getattr(cfg, extra_field, None)
                if value is not None:
                    provider_kwargs[extra_field] = value
            if cfg.type == "codex" and self._db_engine is not None:
                provider_kwargs["db_engine"] = self._db_engine
            if cfg.type == "codex":
                provider_kwargs["name"] = pid
            provider = create_provider(cfg.type, **provider_kwargs)
            if isinstance(provider, ProviderProxy):
                # Capture construction inputs, never the generation's callback.
                plugin_factories.setdefault(provider.plugin_owner, {})[pid] = partial(
                    create_provider, cfg.type, **provider_kwargs
                )
            provider.set_quota_config(
                cfg.quota.model_dump() if cfg.quota is not None else None
            )
            cb = ContextBuilder(
                budget=build_context_budget(self.settings.context),
                provider=provider,
            )
            slots.append(
                ProviderSlot(
                    id=pid,
                    provider=provider,
                    context_builder=cb,
                    default_model=default_model,
                    available_models=available_models,
                    capabilities_by_model=capabilities_by_model,
                    tags_by_model=tags_by_model,
                )
            )
            self._providers_to_close.append(provider)
            logger.info(
                "application.provider_initialized",
                provider_id=pid,
                provider_type=cfg.type,
                model=default_model,
            )

        if slots:
            default_id = self.settings.default_provider or ""
            self._provider_manager = ProviderManager(slots, default_id=default_id)
            if self.plugin_manager is not None and plugin_factories:
                self.plugin_manager.on_provider_activation = partial(
                    self._refresh_plugin_providers, plugin_factories
                )

            from nahida_bot.agent.providers.router import ModelRouter

            self._model_router = ModelRouter(self._provider_manager)
            from nahida_bot.identity.risk_review import ModelRiskReviewer

            self._authorization_gate.reviewer = ModelRiskReviewer(
                self._model_router,
                authorization_cfg.review,
            )
            await self._init_memory_embedding()

            # Create a single AgentLoop with the default provider as fallback
            default_slot = self._provider_manager.default or slots[0]
            self.agent_loop = AgentLoop(
                loop_backend=self.settings.agent_runtime.loop_backend,
                provider=default_slot.provider,
                context_builder=default_slot.context_builder,
                metrics=self._metrics,
                run_store=(
                    self._agent_run_store
                    if self.settings.agent_runtime.canonical_ledger_enabled
                    else None
                ),
                authorization=self._authorization_gate,
                config=self.settings.agent,
            )
        else:
            logger.warning(
                "application.no_provider",
                msg="Provider not configured — agent loop disabled. "
                "Run `nahida-bot auth login <provider>` and configure models.",
            )

    def _refresh_plugin_providers(
        self, by_owner: dict[str, dict[str, Callable[[], ChatProvider]]], owner: str
    ) -> None:
        """Prepare all configured replacements before changing any live reference."""
        from nahida_bot.agent.context import ContextBuilder
        from nahida_bot.plugins.catalog_routes import ProviderProxy

        manager = self._provider_manager
        factories = by_owner.get(owner)
        if manager is None or not factories:
            return
        changes = []
        for pid, factory in factories.items():
            slot = manager.get(pid)
            if slot is None:
                continue
            new = factory()
            if not isinstance(new, ProviderProxy) or new.plugin_owner != owner:
                raise RuntimeError("Configured provider owner changed")
            quota = self.settings.providers[pid].quota
            new.set_quota_config(quota.model_dump() if quota is not None else None)
            new.usage_recorder = self._usage_ledger
            builder = ContextBuilder(budget=slot.context_builder.budget, provider=new)
            changes.append((pid, slot.provider, new, builder))

        for pid, old, new, builder in changes:
            manager.rebind(pid, new, builder)
            if self._model_router is not None:
                self._model_router.clear_cooldowns(pid)
            self._providers_to_close = [
                new if provider is old else provider
                for provider in self._providers_to_close
            ]
            if self.agent_loop is not None and self.agent_loop.provider is old:
                self.agent_loop.provider = new
                self.agent_loop.context_builder = builder
            embedding = self._memory_embedding_provider
            if embedding is not None and embedding.provider_id == pid:
                embedding.rebind(new)

    async def _init_speech(self) -> None:
        """Create shared SpeechService + ArtifactStore from webapi.speech config.

        Both the tts plugin (Channel /speak) and the WebAPI speech routes
        (Desktop TTS) reuse this single instance. When disabled the service
        is None and the plugin falls back to its own config.
        """
        cfg = self.settings.webapi.speech
        if not cfg.enabled or not cfg.backends:
            return
        from nahida_bot.speech.artifact_store import SpeechArtifactStore
        from nahida_bot.speech.config import TtsConfig
        from nahida_bot.speech.service import SpeechService

        tts_config = TtsConfig(
            default_backend=cfg.default_backend,
            backends=dict(cfg.backends),
            voices=dict(cfg.voices),
            default_voice=cfg.default_voice,
            max_text_length=cfg.max_text_length,
            max_concurrency=cfg.max_concurrency,
        )
        self.speech_service = SpeechService(tts_config)
        self.speech_artifact_store = SpeechArtifactStore(
            cfg.artifact_cache_dir,
            ttl_seconds=cfg.artifact_ttl_seconds,
            max_bytes=cfg.artifact_max_bytes,
        )
        logger.info(
            "application.speech_initialized",
            backends=list(cfg.backends),
            voices=list(cfg.voices),
            default_voice=cfg.default_voice,
        )

    async def _init_memory_embedding(self) -> None:
        """Resolve optional memory embedding provider and vector index."""
        if (
            self._provider_manager is None
            or self._model_router is None
            or self._db_engine is None
            or not self.settings.memory.enabled
            or not self.settings.memory.embedding.enabled
        ):
            return

        from nahida_bot.agent.storage.embedding import RoutedEmbeddingProvider
        from nahida_bot.agent.storage.vector import SQLiteVecIndex

        emb_cfg = self.settings.memory.embedding
        routed = self._model_router.resolve_for_task(
            "embedding",
            explicit=emb_cfg.model,
            default_spec="embedding",
            fallback="disabled",
        )
        if routed is None:
            logger.warning(
                "application.memory_embedding_disabled",
                reason="no_embedding_model",
            )
            return

        selected_model = routed.model or routed.slot.default_model
        embed = getattr(routed.slot.provider, "embed_texts", None)
        if not callable(embed):
            logger.warning(
                "application.memory_embedding_disabled",
                reason="provider_without_embeddings",
                provider_id=routed.slot.id,
                model=selected_model,
            )
            return

        self._memory_embedding_provider = RoutedEmbeddingProvider(
            routed.slot.provider,
            provider_id=routed.slot.id,
            model=selected_model,
            dimensions=emb_cfg.dimensions,
            batch_size=emb_cfg.batch_size,
        )

        retrieval_cfg = self.settings.memory.retrieval
        if (
            retrieval_cfg.vector_enabled
            and retrieval_cfg.vector_backend == "sqlite-vec"
        ):
            dimensions = emb_cfg.dimensions
            if dimensions <= 0:
                try:
                    probe = await self._memory_embedding_provider.embed_texts(["0"])
                    dimensions = len(probe[0].embedding) if probe else 0
                except Exception as exc:
                    logger.warning(
                        "application.memory_vector_index_disabled",
                        reason="probe_embed_failed",
                        error=str(exc),
                    )
                    dimensions = 0
            if dimensions <= 0:
                logger.warning(
                    "application.memory_vector_index_disabled",
                    reason="sqlite_vec_requires_dimensions",
                )
            else:
                index = SQLiteVecIndex(self._db_engine, dimensions=dimensions)
                try:
                    await index.setup()
                except Exception as exc:
                    logger.warning(
                        "application.memory_vector_index_disabled",
                        reason="setup_failed",
                        error=str(exc),
                    )
                else:
                    self._memory_vector_index = index

        logger.info(
            "application.memory_embedding_initialized",
            provider_id=routed.slot.id,
            model=selected_model,
            vector_backend=(
                retrieval_cfg.vector_backend if retrieval_cfg.vector_enabled else "none"
            ),
            has_vector_index=self._memory_vector_index is not None,
            reason=routed.reason,
        )

    def _init_workspace_subsystem(self) -> None:
        """Create and initialize the active workspace manager."""
        from nahida_bot.workspace.manager import WorkspaceManager

        manager = WorkspaceManager(Path(self.settings.workspace_base_dir))
        metadata = manager.initialize()
        self.workspace_manager = manager
        logger.info(
            "application.workspace_initialized",
            workspace_id=metadata.workspace_id,
            path=str(manager.workspace_path(metadata.workspace_id)),
        )

    def _init_exec_environment(self) -> None:
        """Bootstrap the dedicated Python venv for exec'd commands.

        Environment separation only (same OS user, same filesystem): the
        goal is that pip installs from model-authored scripts can never
        mutate the bot's own runtime. Failure is fatal on purpose — a
        configured-but-broken venv must not silently degrade exec back to
        the shared bot environment.
        """
        from nahida_bot.core.exec_env import configure_exec_venv, ensure_exec_venv

        venv = configure_exec_venv(self.settings.exec_venv_path)
        if venv is None:
            logger.info("application.exec_venv_disabled")
            return
        ensure_exec_venv()
        logger.info("application.exec_venv_ready", path=str(venv))

    def _init_scheduler(self) -> None:
        """Create the SessionRunner and SchedulerService."""
        from nahida_bot.agent.media.resolver import MediaPolicy, MediaResolver
        from nahida_bot.core.session_runner import SessionRunner
        from nahida_bot.scheduler.repository import CronRepository
        from nahida_bot.scheduler.service import SchedulerService

        if self._db_engine is None:
            return

        tool_registry = (
            self.plugin_manager.tool_registry
            if self.plugin_manager is not None
            else None
        )
        supplement_registry = (
            self.plugin_manager.supplement_registry
            if self.plugin_manager is not None
            else None
        )

        # Build media infrastructure from multimodal config
        multimodal = self.settings.multimodal
        assert self._media_store is not None
        media_policy = MediaPolicy(
            max_image_bytes=multimodal.max_image_bytes,
            supported_mime_types=("image/jpeg", "image/png", "image/webp"),
            max_images_per_turn=multimodal.max_images_per_turn,
        )
        media_resolver = MediaResolver(cache=self._media_store, policy=media_policy)

        # Phase 5 transcript replay projector. Built only when the flag is on
        # and the canonical-run store is available; SessionRunner falls back to
        # the legacy plain-text history path otherwise.
        transcript_projector = None
        if (
            self.settings.agent_runtime.transcript_replay_enabled
            and self._agent_run_store is not None
        ):
            from nahida_bot.agent.runtime.transcript import TranscriptProjector

            transcript_projector = TranscriptProjector(self._agent_run_store)

        if self.memory_postprocessor is not None and self.memory_postprocessor.closed:
            consolidation = self.settings.memory.consolidation
            self.memory_postprocessor = PostprocessQueue(
                max_pending=consolidation.max_pending,
                max_pending_bytes=consolidation.max_pending_bytes,
            )
        self.session_runner = SessionRunner(
            agent_loop=self.agent_loop,
            coordination_store=self.coordination_store,
            coordination_backend=self.settings.agent_runtime.coordination_backend,
            max_session_tasks=self.settings.agent_runtime.max_session_tasks,
            memory_store=self.memory_store,
            provider_manager=self._provider_manager,
            model_router=self._model_router,
            workspace_manager=self.workspace_manager,
            tool_registry=tool_registry,
            max_history_turns=self.settings.router.max_history_turns,
            context_config=self.settings.context,
            multimodal_config=multimodal,
            memory_retrieval_config=self.settings.memory.retrieval,
            memory_working_profile_config=self.settings.memory.working_profile,
            memory_embedding_provider=self._memory_embedding_provider,
            memory_vector_index=self._memory_vector_index,
            memory_embed_after_consolidation=(
                self.settings.memory.embedding.enabled
                and self.settings.memory.embedding.embed_after_consolidation
            ),
            memory_consolidation_rule_based_enabled=(
                self.settings.memory.consolidation.rule_based_enabled
            ),
            group_context_max_messages=(
                self.settings.router.group_context.max_messages
                if self.settings.router.group_context.enabled
                else 0
            ),
            group_context_ttl_seconds=self.settings.router.group_context.ttl_seconds,
            group_context_max_chars=self.settings.router.group_context.max_chars,
            group_time_slicing=self.settings.router.group_time_slicing,
            group_context_topic_gap_seconds=(
                self.settings.router.group_context.topic_gap_seconds
            ),
            group_context_continuity_gap_seconds=(
                self.settings.router.group_context.continuity_gap_seconds
            ),
            media_resolver=media_resolver,
            channel_registry=self.channel_registry,
            supplement_registry=supplement_registry,
            enable_silent_reply=self.settings.enable_silent_reply,
            document_store_manager=self.document_store_manager,
            kb_auto_recall_config=self.settings.kb_auto_recall,
            kb_plugin_resolver=self._kb_plugin_resolver,
            transcript_projector=transcript_projector,
            memory_postprocessor=self.memory_postprocessor,
        )

        from nahida_bot.agent.orchestration import (
            AgentOrchestrator,
            ChannelCompletionDeliverer,
            LocalAgentRunExecutor,
            OrchestrationConfig,
            SQLiteBackgroundTaskStore,
        )

        task_store = SQLiteBackgroundTaskStore(
            self._db_engine, coordinated=self._coordinator_native is not None
        )
        self.orchestration_service = AgentOrchestrator(
            loop_backend=self.settings.agent_runtime.loop_backend,
            executor=LocalAgentRunExecutor(self.session_runner),
            task_graph=self._coordinator_native.TaskGraph()
            if self._coordinator_native
            else None,
            task_store=task_store,
            memory_store=self.memory_store,
            config=OrchestrationConfig(
                system_prompt=self.settings.system_prompt,
                subagent_notifications_enabled=(
                    self.settings.agent.subagent_notifications_enabled
                ),
            ),
            # Issue #41: route subagent completion notifications back to the
            # channel the user spoke to, so background task results are
            # actually visible instead of only landing in parent-session
            # memory. ``channel_registry`` is populated lazily as channel
            # plugins register, so the deliverer resolves channels at
            # delivery time.
            completion_deliverer=ChannelCompletionDeliverer(
                self.channel_registry, event_bus=self.event_bus
            ),
        )

        if self._coordinator_native:
            self.session_runner.orchestrator = self.orchestration_service

        # Register image_understand tool when fallback mode is "tool"
        if multimodal.image_fallback_mode == "tool" and tool_registry is not None:
            from nahida_bot.plugins.registry import ToolEntry

            if tool_registry.get("image_understand") is None:
                tool_registry.register(
                    ToolEntry(
                        name="image_understand",
                        description=(
                            "Analyze an image attached to the current conversation. "
                            "Returns a detailed description, any visible text (OCR), "
                            "and safety observations."
                        ),
                        parameters={
                            "type": "object",
                            "properties": {
                                "media_id": {
                                    "type": "string",
                                    "description": (
                                        "The media ID of the image to analyze. "
                                        "Use 'latest' for the most recent image."
                                    ),
                                },
                                "question": {
                                    "type": "string",
                                    "description": (
                                        "Optional specific question about the image."
                                    ),
                                },
                            },
                            "required": ["media_id"],
                            "additionalProperties": False,
                        },
                        handler=self.session_runner.handle_image_understand_tool,
                        plugin_id="builtin",
                    )
                )

        repo = CronRepository(
            self._db_engine, loop_backend=self.settings.agent_runtime.loop_backend
        )
        from nahida_bot.scheduler.models import SchedulerConfig

        scheduler_cfg = self.settings.scheduler
        self.scheduler_service = SchedulerService(
            repo,
            coordination_store=self.coordination_store,
            script_permits=self._coordinator_native.PermitPool(
                scheduler_cfg.max_concurrent_fires
            )
            if self._coordinator_native
            else None,
            exec_runner=self.exec_runner,
            authorization=self._authorization_gate,
            runner=self.session_runner,
            channel_registry=self.channel_registry,
            message_delivery_store=self.message_delivery_store,
            event_bus=self.event_bus,
            system_prompt=self.settings.system_prompt,
            app_name=self.settings.app_name,
            config=SchedulerConfig(
                poll_interval_seconds=scheduler_cfg.poll_interval_seconds,
                max_concurrent_fires=scheduler_cfg.max_concurrent_fires,
                job_timeout_seconds=scheduler_cfg.job_timeout_seconds,
                min_interval_seconds=scheduler_cfg.min_interval_seconds,
                max_prompt_chars=scheduler_cfg.max_prompt_chars,
                max_jobs_per_chat=scheduler_cfg.max_jobs_per_chat,
                failure_retry_seconds=scheduler_cfg.failure_retry_seconds,
                max_consecutive_failures=scheduler_cfg.max_consecutive_failures,
                max_fire_lateness_seconds=scheduler_cfg.max_fire_lateness_seconds,
                memory_dreaming_enabled=scheduler_cfg.memory_dreaming_enabled,
                memory_dreaming_interval_seconds=(
                    scheduler_cfg.memory_dreaming_interval_seconds
                ),
                memory_dreaming_initial_delay_seconds=(
                    scheduler_cfg.memory_dreaming_initial_delay_seconds
                ),
                memory_dreaming_session_limit=(
                    scheduler_cfg.memory_dreaming_session_limit
                ),
                memory_dreaming_recent_turn_limit=(
                    scheduler_cfg.memory_dreaming_recent_turn_limit
                ),
                memory_dreaming_model=scheduler_cfg.memory_dreaming_model,
            ),
            enable_silent_reply=self.settings.enable_silent_reply,
        )
        if self.plugin_manager is not None:
            self.plugin_manager.scheduler_service = self.scheduler_service
            self.plugin_manager.set_runtime_services(
                workspace_manager=self.workspace_manager,
                memory_store=self.memory_store,
                message_delivery_store=self.message_delivery_store,
                plugin_data_repo=self._plugin_data_repo,
                plugin_secret_repo=self._plugin_secret_repo,
                provider_manager=self._provider_manager,
                model_router=self._model_router,
                scheduler_service=self.scheduler_service,
                orchestration_service=self.orchestration_service,
                task_manager=self.task_manager,
                document_store_manager=self.document_store_manager,
                temp_file_service=self.temp_file_service,
            )
        logger.info("application.scheduler_initialized")

    def _init_webapi(self) -> None:
        """Create the WebAPI service."""
        from nahida_bot.agent.usage import UsageRecorder
        from nahida_bot.gateway.app import WebAPIApp

        cfg = self.settings.webapi
        if not cfg.enabled:
            logger.info("application.webapi_disabled")
            return

        host = cfg.host or self.settings.host
        port = cfg.port or self.settings.port

        webui_password_configured = bool(self.settings.webui.auth.admin_password_hash)
        if (
            not cfg.auth_token
            and not webui_password_configured
            and host not in ("127.0.0.1", "localhost", "::1")
        ):
            logger.warning(
                "application.webapi_no_auth_on_public_interface",
                host=host,
                _msg="WebAPI is exposed on a non-loopback interface without "
                "webui.auth.admin_password_hash or webapi.auth_token.",
            )

        self._usage_ledger = UsageRecorder()

        self.webapi_service = WebAPIApp(
            application=self,
            host=host,
            port=port,
            auth_token=cfg.auth_token,
            cors_origins=list(cfg.cors_origins),
        )
        logger.info("application.webapi_initialized", host=host, port=port)

    def _get_plugin_configs(self) -> dict[str, dict[str, Any]]:
        """Extract plugin-specific configs from settings.

        Settings with ``extra="allow"`` stores arbitrary top-level keys.
        Any key that doesn't match a known Settings field is treated as
        plugin config. The key name must match a plugin id.
        """
        known_fields = set(Settings.model_fields.keys())
        plugin_configs: dict[str, dict[str, Any]] = {}
        for key, value in self.settings.model_dump().items():
            if key not in known_fields and isinstance(value, dict):
                plugin_configs[key] = value
        return plugin_configs

    async def _discover_plugins(self) -> None:
        """Discover builtin and user plugins without loading them."""
        if self.plugin_manager is None:
            return

        await self._discover_builtin_plugin_module("nahida_bot.plugins.builtin")

        # Discover builtin channels from nahida_bot/channels/
        if self.settings.discover_builtin_channels:
            try:
                import nahida_bot.channels as channels_pkg

                channels_file = channels_pkg.__file__
                if channels_file is not None:
                    builtin_channels_path = Path(channels_file).parent
                    await self.plugin_manager.discover([builtin_channels_path])
            except ImportError:
                pass

        builtin_plugin_modules = (
            "nahida_bot.plugins.mcp",
            "nahida_bot.plugins.conversation_joiner",
            "nahida_bot.plugins.image_generation",
            "nahida_bot.plugins.meme_library",
            "nahida_bot.plugins.knowledge_base",
            "nahida_bot.plugins.pomodoro",
            "nahida_bot.plugins.todo",
            "nahida_bot.plugins.caldav",
            "nahida_bot.plugins.calendar",
            "nahida_bot.plugins.notification_router",
            "nahida_bot.plugins.daily_brief",
            "nahida_bot.plugins.tts",
        )
        for module_name in builtin_plugin_modules:
            await self._discover_builtin_plugin_module(module_name)

        plugin_paths = [Path(p).resolve() for p in self.settings.plugin_paths]
        await self.plugin_manager.discover(plugin_paths)

    async def _discover_builtin_plugin_module(self, module_name: str) -> None:
        """Discover one built-in plugin package by module name."""
        if self.plugin_manager is None:
            return
        # Package __init__ may import the plugin implementation. Discovery
        # must read its manifest before deciding whether imports are allowed.
        package = (
            Path(__file__).resolve().parents[1].joinpath(*module_name.split(".")[1:])
        )
        if (package / "plugin.yaml").is_file():
            await self.plugin_manager.discover([package])

    def _inject_plugin_configs(self) -> None:
        """Apply plugin config and framework-reserved lifecycle settings."""
        if self.plugin_manager is None:
            return

        plugin_configs = self._get_plugin_configs()
        for record in self.plugin_manager.list_plugins():
            plugin_id = record.manifest.id
            self.plugin_manager.apply_config(
                plugin_id,
                plugin_configs.get(plugin_id, {}),
            )

    async def start(self) -> None:
        """Start the application."""
        # Child tasks inherit this sink, but another application on the same
        # loop and the caller of start() do not.
        with capture(self.performance.sink):
            await self._start()

    async def _start(self) -> None:
        if not self._initialized:
            await self.initialize()

        if self._started:
            logger.warning("application.already_started")
            return

        try:
            logger.info(
                "application.starting",
                app_name=self.settings.app_name,
            )
            if self.plugin_manager is not None:
                await self.plugin_manager.load_all(phase="post-agent")
                await self.plugin_manager.enable_all(phase="post-agent")

            # Create and start the message router
            assert self.plugin_manager is not None
            motion_planner = None
            cfg = self.settings.motion_planner
            if cfg.enabled and self._model_router is not None:
                from nahida_bot.agent.motion_planner import LLMMotionPlanner

                motion_planner = LLMMotionPlanner(
                    self._model_router,
                    model_tag=cfg.model_tag,
                    timeout_seconds=cfg.timeout_seconds,
                )
                logger.info(
                    "application.motion_planner_initialized",
                    model_tag=cfg.model_tag,
                )
            self.message_router = MessageRouter(
                event_bus=self.event_bus,
                command_registry=self.plugin_manager.command_registry,
                command_matcher=CommandMatcher(),
                channel_registry=self.channel_registry,
                runner=self.session_runner,
                workspace_manager=self.workspace_manager,
                config=RouterConfig(
                    system_prompt=self.settings.system_prompt,
                    max_history_turns=self.settings.router.max_history_turns,
                    agent_enabled=self.settings.router.agent_enabled,
                    command_timeout_seconds=self.settings.router.command_timeout_seconds,
                    command_timeout_message=self.settings.router.command_timeout_message,
                    reply_to_inbound=self.settings.router.reply_to_inbound,
                    show_reasoning=self.settings.router.show_reasoning,
                    reasoning_max_chars=self.settings.router.reasoning_max_chars,
                    group_context_enabled=self.settings.router.group_context.enabled,
                    group_time_slicing=self.settings.router.group_time_slicing,
                    group_max_active_runs=self.settings.router.group_max_active_runs,
                    pending_messages=self.settings.router.pending_messages,
                    enable_silent_reply=self.settings.enable_silent_reply,
                ),
                identity_resolver=self._identity_resolver,
                chat_metadata_store=self.chat_metadata_store,
                temp_file_service=self.temp_file_service,
                motion_planner=motion_planner,
                mute_service=self._build_chat_mute_service(),
            )
            await self.message_router.start()

            # Start scheduler (after router, so it can resolve sessions)
            if self.scheduler_service is not None:
                # Update the shared runner with the final tool registry
                if self.session_runner is not None:
                    self.session_runner.tool_registry = (
                        self.plugin_manager.tool_registry
                    )
                    self.session_runner.supplement_registry = (
                        self.plugin_manager.supplement_registry
                    )
                self.scheduler_service.wire_runtime(
                    message_router=self.message_router,
                    message_delivery_store=self.message_delivery_store,
                )
                await self.scheduler_service.start()

            # Start periodic media cache cleanup
            if self._media_store is not None:
                self.task_manager.spawn_interval(
                    "media-cache-cleanup",
                    self._media_cache_cleanup_once,
                    owner="core.media",
                    interval_seconds=max(self._media_store.ttl_seconds, 300),
                )

            if self.temp_file_service is not None:
                self.task_manager.spawn_interval(
                    "plugin-temp-cleanup",
                    self._plugin_temp_cleanup_once,
                    owner="core.temp",
                    interval_seconds=300,
                )

            # Start webapi (after scheduler)
            if self.webapi_service is not None:
                await self.webapi_service.start()

            result = await self.event_bus.publish(
                AppStarted(
                    payload=AppLifecyclePayload(
                        app_name=self.settings.app_name,
                        debug=self.settings.debug,
                    ),
                    source="core.app.start",
                )
            )
            if result.failures:
                details = "; ".join(
                    f"{f.handler_name}: {f.error}" for f in result.failures
                )
                raise StartupError(
                    f"Lifecycle handler(s) failed during start: {details}"
                )
            await self.performance.start()
            self._started = True
            self._started_at = datetime.now(UTC)
            logger.info(
                "application.started",
                app_name=self.settings.app_name,
            )
        except Exception as e:
            logger.exception(
                "application.start_failed",
                app_name=self.settings.app_name,
            )
            raise StartupError(f"Failed to start application: {e}") from e

    def _build_chat_mute_service(self) -> ChatMuteService:
        from nahida_bot.db.repositories.sqlite_chat_mute_repo import (
            SQLiteChatMuteRepository,
        )

        assert self._db_engine is not None
        return ChatMuteService(
            SQLiteChatMuteRepository(self._db_engine),
            self.settings.mute,
            self._authorization_gate,
        )

    async def _media_cache_cleanup_once(self) -> None:
        """Purge expired entries from the media cache (single pass)."""
        store = self._media_store
        if store is None:
            return
        try:
            removed = await store.cleanup_expired()
            if removed:
                logger.debug("media_cache.cleanup", removed=removed)
        except Exception:
            logger.warning("media_cache.cleanup_failed", exc_info=True)

    @property
    def media_store(self) -> MediaStore | None:
        """Shared media store (None until scheduler initialization).

        Channel plugins resolve this via ``api.get_media_store()`` so eager
        downloads share the resolver's key locks, TTL, and cleanup.
        """
        return self._media_store

    @property
    def model_router(self):
        """Unified ModelRouter (None until provider manager initialization).

        Gateway-side text generation (``POST /api/generate``) resolves
        task-bound models through this router.
        """
        return self._model_router

    async def _plugin_temp_cleanup_once(self) -> None:
        """Purge expired plugin-managed temporary files."""
        service = self.temp_file_service
        if service is None:
            return
        try:
            removed = await service.cleanup_expired()
            if removed:
                logger.debug("plugin_temp.cleanup", removed=removed)
        except Exception:
            logger.warning("plugin_temp.cleanup_failed", exc_info=True)

    async def stop(
        self,
        *,
        mode: ShutdownMode = "drain",
        abort_event: asyncio.Event | None = None,
    ) -> None:
        """Stop the application gracefully."""
        was_started = self._started
        try:
            if not was_started:
                logger.warning("application.stop_without_start")
                # Subsystems may already have started before a later step in
                # start() failed; tear them down in reverse startup order.
                if self.webapi_service is not None:
                    await self.webapi_service.stop()
                if self.scheduler_service is not None:
                    await self.scheduler_service.stop()
                if self.message_router is not None:
                    await self.message_router.stop(
                        mode="abort",
                        abort_event=abort_event,
                    )
                if self.orchestration_service is not None:
                    await self.orchestration_service.shutdown(timeout=0.0)
                if (
                    self.plugin_manager is not None
                    and self.settings.agent_runtime.plugin_backend == "rust"
                ):
                    self.plugin_manager.fence()
                await self.task_manager.shutdown(timeout=10.0)
                if self.memory_postprocessor is not None:
                    await self.memory_postprocessor.close(timeout=0.0)
                if self.plugin_manager is not None:
                    await self.plugin_manager.shutdown_all()
                # Supervisor may have started during a partially-failed init.
                if self.process_supervisor is not None:
                    await self.process_supervisor.shutdown(timeout=10.0)
            else:
                logger.info(
                    "application.stopping",
                    app_name=self.settings.app_name,
                )
                await self.event_bus.publish(
                    AppStopping(
                        payload=AppLifecyclePayload(
                            app_name=self.settings.app_name,
                            debug=self.settings.debug,
                        ),
                        source="core.app.stop",
                    )
                )
                # Shut down webapi before scheduler
                if self.webapi_service is not None:
                    await self.webapi_service.stop()

                # Shut down scheduler before message router
                if self.scheduler_service is not None:
                    await self.scheduler_service.stop()

                # Shut down message router before plugins
                if self.message_router is not None:
                    await self.message_router.stop(
                        mode=mode,
                        abort_event=abort_event,
                    )

                if self.orchestration_service is not None:
                    await self.orchestration_service.shutdown(
                        timeout=(
                            30.0
                            if mode == "drain"
                            and not (abort_event is not None and abort_event.is_set())
                            else 0.0
                        ),
                    )
                # Stop every producer before draining committed-turn maintenance.
                if (
                    self.plugin_manager is not None
                    and self.settings.agent_runtime.plugin_backend == "rust"
                ):
                    self.plugin_manager.fence()
                await self.task_manager.shutdown(timeout=10.0)
                if self.memory_postprocessor is not None:
                    await self.memory_postprocessor.close(
                        timeout=(
                            self.settings.memory.consolidation.shutdown_timeout_seconds
                            if mode == "drain"
                            and not (abort_event is not None and abort_event.is_set())
                            else 0.0
                        ),
                    )

                # Shut down plugins before event bus
                if self.plugin_manager is not None:
                    await self.plugin_manager.shutdown_all()

                # Shut down the process supervisor LAST (after plugins/channels
                # disconnect), so sidecars such as SSH tunnels remain available
                # while dependent channels are closing their connections.
                if self.process_supervisor is not None:
                    await self.process_supervisor.shutdown(timeout=10.0)

                self._started = False

                await self.event_bus.publish(
                    AppStopped(
                        payload=AppLifecyclePayload(
                            app_name=self.settings.app_name,
                            debug=self.settings.debug,
                        ),
                        source="core.app.stop",
                    )
                )
                await self.event_bus.shutdown(timeout=1.0)

            # Always clean up resources, even if startup didn't fully complete.
            await self.exec_runner.close()
            if self.memory_postprocessor is not None:
                await self.memory_postprocessor.close(timeout=0.0)
            for provider in self._providers_to_close:
                close_fn = getattr(provider, "close", None)
                if close_fn is not None:
                    await close_fn()
            self._providers_to_close.clear()
            if self._db_engine is not None:
                await self._db_engine.close()
                self._db_engine = None

            if self._shutdown_event is not None:
                self._shutdown_event.set()
        except Exception as e:
            logger.exception(
                "application.stop_failed",
                app_name=self.settings.app_name,
            )
            raise ApplicationError(f"Failed to stop application: {e}") from e
        finally:
            await self.performance.stop()
        logger.info("application.stopped", app_name=self.settings.app_name)

    def request_shutdown(self, sig: signal.Signals | None = None) -> None:
        """Request application shutdown from external callers or signals."""
        shutdown_already_requested = (
            self._shutdown_event is not None and self._shutdown_event.is_set()
        )

        if sig == signal.SIGTERM:
            self._request_shutdown_abort()
            logger.info("application.shutdown_requested", signal="SIGTERM")
        elif sig == signal.SIGINT:
            if shutdown_already_requested:
                if (
                    self._shutdown_abort_event is not None
                    and not self._shutdown_abort_event.is_set()
                ):
                    self._print_shutdown_notice(
                        "Second Ctrl+C received. Aborting active agent run(s)."
                    )
                self._request_shutdown_abort()
            else:
                self._shutdown_mode = "drain"
                active_runs = self._active_agent_run_count()
                if active_runs:
                    self._print_shutdown_notice(
                        "Shutdown requested. Waiting for "
                        f"{active_runs} active agent run(s) to finish. "
                        "Press Ctrl+C again to abort."
                    )
                else:
                    self._print_shutdown_notice("Shutdown requested. Exiting.")
        elif not shutdown_already_requested:
            self._shutdown_mode = "drain"

        if self._shutdown_event is not None:
            self._shutdown_event.set()

    def _request_shutdown_abort(self) -> None:
        self._shutdown_mode = "abort"
        if self._shutdown_abort_event is not None:
            self._shutdown_abort_event.set()

    def _active_agent_run_count(self) -> int:
        if self.message_router is None:
            return 0
        return self.message_router.active_agent_run_count

    def _print_shutdown_notice(self, message: str) -> None:
        print(f"\n{message}", file=sys.stderr, flush=True)

    async def run(self) -> None:
        """Run the application until interrupted."""
        self._shutdown_event = asyncio.Event()
        self._shutdown_abort_event = asyncio.Event()
        self._shutdown_mode = "drain"
        await self.start()

        loop = asyncio.get_running_loop()
        registered_signals: list[signal.Signals] = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_shutdown, sig)
                registered_signals.append(sig)
            except (NotImplementedError, RuntimeError):
                # Signal handlers may be unavailable on some platforms/runtimes.
                logger.debug(
                    "application.signal_handler_unavailable",
                    signal=str(sig),
                )
                continue

        try:
            await self._shutdown_event.wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            self.request_shutdown(signal.SIGINT)
            logger.info("application.interrupt_received")
        finally:
            stop_task = asyncio.create_task(
                self.stop(
                    mode=self._shutdown_mode,
                    abort_event=self._shutdown_abort_event,
                )
            )
            try:
                while True:
                    try:
                        await asyncio.shield(stop_task)
                        break
                    except (KeyboardInterrupt, asyncio.CancelledError):
                        # On platforms where add_signal_handler is unavailable,
                        # a second Ctrl+C cancels the main task. Convert it into
                        # the same abort signal used by Unix handlers.
                        self.request_shutdown(signal.SIGINT)
                        if stop_task.done():
                            break
            finally:
                for sig in registered_signals:
                    loop.remove_signal_handler(sig)
                if not stop_task.done():
                    self._request_shutdown_abort()
                    stop_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await stop_task
                elif stop_task.exception() is not None:
                    stop_task.result()

    @property
    def is_initialized(self) -> bool:
        """Check if application is initialized."""
        return self._initialized

    def _kb_plugin_resolver(self) -> Any | None:
        """Return the loaded KnowledgeBasePlugin instance, if any.

        KB auto-recall delegates its search to the plugin so both paths share
        one hybrid retrieval implementation. The lookup is lazy because the
        plugin loads in the ``post-agent`` phase, after SessionRunner is built.
        """
        if self.plugin_manager is None:
            return None
        return self.plugin_manager.active_instance("knowledge_base")

    @property
    def is_started(self) -> bool:
        """Check if application is started."""
        return self._started

    @property
    def started_at(self) -> datetime | None:
        """Return UTC datetime when the application was started, or None."""
        return self._started_at

    @property
    def version(self) -> str:
        """Return the application version (base + git hash when available)."""
        from nahida_bot.version import get_version

        return get_version()


def _model_capabilities_from_config(raw: dict[str, Any]) -> "ModelCapabilities":
    """Create ModelCapabilities from config, ignoring unknown keys."""
    from nahida_bot.agent.providers import ModelCapabilities

    if not raw:
        return ModelCapabilities()
    allowed = set(ModelCapabilities.__dataclass_fields__.keys())
    values = {key: value for key, value in raw.items() if key in allowed}
    if "supported_image_mime_types" in values and isinstance(
        values["supported_image_mime_types"], list
    ):
        values["supported_image_mime_types"] = tuple(
            str(item) for item in values["supported_image_mime_types"]
        )
    return ModelCapabilities(**values)


def _with_context_1m_capability(
    capabilities: "ModelCapabilities",
) -> "ModelCapabilities":
    """Apply Anthropic provider-level context_1m to models without a window."""
    from dataclasses import replace

    if (
        capabilities.context_window is not None
        or capabilities.max_context_window is not None
    ):
        return capabilities
    return replace(capabilities, context_window=1_000_000)


def _provider_model_entries(
    raw_models: list[Any],
) -> list[tuple[str, dict[str, Any], list[str]]]:
    """Normalize provider model config into ``(model_name, capabilities, tags)`` triples."""
    from nahida_bot.core.config import ProviderModelConfig

    entries: list[tuple[str, dict[str, Any], list[str]]] = []
    for raw in raw_models:
        if isinstance(raw, str):
            name = raw.strip()
            if name:
                entries.append((name, {}, []))
            continue
        if isinstance(raw, ProviderModelConfig):
            name = raw.name.strip()
            if name:
                entries.append((name, raw.capabilities, raw.tags))
    return entries
