"""Application configuration."""

import os
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, model_validator

from nahida_bot.core.authorization_config import AuthorizationConfig

ImageFallbackMode = Literal["auto", "tool", "off"]
MediaContextPolicy = Literal["cache_aware", "description_only", "native_recent"]

# Marks a config field whose value must never be echoed verbatim by any
# surface (WebUI redaction, CLI output, logs). Consumers derive the full
# sensitive-path set from the model tree; see core.config_secrets.
SensitiveStr = Annotated[str, Field(json_schema_extra={"nahida_sensitive": True})]


class ProviderModelConfig(BaseModel):
    """One model entry under a provider."""

    model_config = ConfigDict(frozen=True, extra="allow")

    name: str
    tags: list[str] = Field(default_factory=list)
    capabilities: dict[str, Any] = Field(default_factory=dict)


ProviderModelEntry = str | ProviderModelConfig


class ProviderQuotaConfig(BaseModel):
    """Optional provider-owned balance or subscription quota settings."""

    model_config = ConfigDict(frozen=True, extra="allow")

    adapter: str = ""
    url: str = ""
    api_key: SensitiveStr = ""
    team: bool = False
    organization_id: str = ""
    project_id: str = ""
    windows: list[dict[str, Any]] = Field(default_factory=list)


class ProviderEntryConfig(BaseModel):
    """One provider entry in the multi-provider dict."""

    model_config = ConfigDict(frozen=True, extra="allow")

    type: str = "openai-compatible"
    api_key: SensitiveStr = ""
    base_url: str = ""
    models: list[ProviderModelEntry] = Field(default_factory=list)
    quota: ProviderQuotaConfig | None = None


class MultimodalConfig(BaseModel):
    """Multimodal context configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    image_fallback_mode: ImageFallbackMode = "auto"
    media_context_policy: MediaContextPolicy = "cache_aware"
    image_fallback_model: str = ""
    max_images_per_turn: int = Field(default=4, ge=0)
    max_image_bytes: int = Field(default=10485760, ge=0)  # 10 MB
    media_cache_ttl_seconds: int = Field(default=3600, ge=0)


class AgentConfig(BaseModel):
    """Agent loop configuration."""

    model_config = ConfigDict(frozen=True, extra="allow")

    # A small default steps to prevent unexpected long-running loops.
    max_steps: int = Field(default=8, ge=1)
    group_reply_enabled: bool = True
    provider_timeout_seconds: float = Field(default=120.0, ge=0)
    retry_attempts: int = Field(default=2, ge=0)
    retry_backoff_seconds: float = Field(default=0.2, ge=0)
    tool_timeout_seconds: float = Field(default=135.0, ge=0)
    max_parallel_tools: int = Field(default=4, ge=1, le=16)
    tool_timeout_overrides: dict[
        str, Annotated[float, Field(gt=0, allow_inf_nan=False)]
    ] = Field(default_factory=dict)
    tool_retry_attempts: int = Field(default=1, ge=0)
    tool_retry_backoff_seconds: float = Field(default=0.1, ge=0)
    max_tool_log_chars: int = Field(default=400, ge=0)
    tool_output_token_limit: int = Field(default=6000, ge=256)
    tool_output_token_overrides: dict[str, Annotated[int, Field(ge=256)]] = Field(
        default_factory=dict
    )
    subagent_notifications_enabled: bool = Field(
        default=False,
        description="Send subagent completion notifications to the originating chat.",
    )
    tool_use_system_prompt: str = (
        "Tool use policy: When a tool is needed, call it through the structured "
        "tool/function calling interface. Do not merely say that you will call a "
        "tool. After tool results are provided, continue reasoning from the "
        "results and produce the final user-facing answer."
    )
    provider_error_template: str = (
        "Service temporarily unavailable ({code}). Please try again later."
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_group_reply_switch(cls, values: Any) -> Any:
        """Keep the legacy opt-out without carrying forward a separate deadline."""
        if not isinstance(values, dict) or "group_reply_timeout_seconds" not in values:
            return values
        values = values.copy()
        old_timeout = values.pop("group_reply_timeout_seconds")
        if isinstance(old_timeout, (int, float, str)) and float(old_timeout) == 0:
            values.setdefault("group_reply_enabled", False)
        return values


class AgentRuntimeConfig(BaseModel):
    """Agent runtime / canonical-ledger configuration (agent-loop repair).

    Phase 1 adds the canonical run ledger (best-effort dual-write of run
    events + execution receipts). It is purely additive — no user-facing
    behaviour change — so the flag only controls whether the ledger is
    written. Default off in code; enabled in this repo's config.yaml to
    collect data. Later phases add receipt verification, channel progress,
    and legacy-history mode under the same block.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    canonical_ledger_enabled: bool = False

    transcript_replay_enabled: bool = False

    # Startup-only. An explicit native choice never falls back mid-session.
    coordination_backend: Literal["python", "rust"] = "python"
    # Catalog selection is independent of the host and M4 session backend.
    plugin_backend: Literal["python", "rust"] = "python"
    # Single owner for Agent runs, Cron admission and subagent scheduling.
    loop_backend: Literal["python", "rust"] = "python"
    trusted_plugin_ids: frozenset[str] | None = None
    plugin_drain_seconds: float = Field(default=5.0, gt=0, le=60)
    max_session_tasks: int = Field(default=256, ge=1, le=4096)
    max_tool_invocations: int = Field(default=256, ge=1, le=65536)


ReasoningPolicyValue = Literal["strip", "append", "budget"]


class ContextConfig(BaseModel):
    """Context window budget configuration."""

    model_config = ConfigDict(frozen=True, extra="allow")

    max_tokens: int = Field(default=272000, ge=1)
    reserved_tokens: int = Field(default=10000, ge=0)
    max_chars: int | None = None
    reserved_chars: int = Field(default=0, ge=0)
    # Larger summaries help preserve more dropped context on modern long-window models.
    summary_max_chars: int = Field(default=2000, ge=0)
    model_compaction_enabled: bool = True
    compaction_timeout_seconds: float = Field(default=60.0, gt=0)
    compaction_summary_max_chars: int = Field(default=12000, ge=256)
    compaction_history_tokens: int = Field(default=60000, ge=1)
    compaction_keep_recent_turns: int = Field(default=4, ge=1)
    compaction_max_input_chars: int = Field(default=180000, ge=1024)
    compaction_max_per_run: int = Field(default=3, ge=1)
    compaction_cooldown_steps: int = Field(default=2, ge=0)
    compaction_min_savings: float = Field(default=0.1, ge=0, lt=1)
    reasoning_policy: ReasoningPolicyValue = "budget"
    max_reasoning_tokens: int = Field(default=2000, ge=0)


class SchedulerConfigModel(BaseModel):
    """Scheduler service configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    poll_interval_seconds: float = Field(default=1.0, ge=0.1)
    max_concurrent_fires: int = Field(default=5, ge=1)
    job_timeout_seconds: float = Field(default=900.0, ge=1)
    min_interval_seconds: int = Field(default=60, ge=1)
    max_prompt_chars: int = Field(default=12000, ge=1)
    max_jobs_per_chat: int = Field(default=20, ge=1)
    failure_retry_seconds: int = Field(default=300, ge=1)
    max_consecutive_failures: int = Field(default=3, ge=1)
    max_fire_lateness_seconds: int = Field(default=300, ge=0)
    memory_dreaming_enabled: bool = True
    memory_dreaming_interval_seconds: int = Field(default=3600, ge=60)
    memory_dreaming_initial_delay_seconds: int = Field(default=300, ge=0)
    memory_dreaming_session_limit: int = Field(default=20, ge=1)
    memory_dreaming_recent_turn_limit: int = Field(default=40, ge=2)
    memory_dreaming_model: str = ""


class NodeProtocolConfigModel(BaseModel):
    """Gateway-Node protocol configuration (WebSocket node layer)."""

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = True
    heartbeat_interval_ms: int = Field(default=15000, ge=1000)
    heartbeat_timeout_ms: int = Field(default=45000, ge=2000)
    pairing_ttl_seconds: int = Field(default=600, ge=10)
    node_token_ttl_seconds: int = Field(default=0, ge=0, description="0 = no expiry")


class WebApiSpeechConfigModel(BaseModel):
    """Speech pipeline configuration for the WebAPI / Desktop TTS path.

    Independent from the ``plugins.tts`` config: users can run the speak
    plugin (Channel ``/speak``) without exposing the REST surface, or vice
    versa. To share one GPT-SoVITS instance across both, use a YAML anchor::

        webapi:
          speech: &tts
            backends:
              default: {type: gpt-sovits-v2, base_url: "http://127.0.0.1:9880"}
            voices:
                nahida: {ref_audio_path: "/data/nahida.wav", prompt_text: "…"}
        plugins:
          tts:
            enabled: true
            config: *tts
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = False
    # Raw backend / voice dicts; SpeechService parses them per provider type.
    backends: dict[str, dict[str, Any]] = Field(default_factory=dict)
    voices: dict[str, dict[str, Any]] = Field(default_factory=dict)
    default_backend: str = "default"
    default_voice: str = ""
    artifact_cache_dir: str = "./data/speech_cache"
    artifact_ttl_seconds: int = Field(default=6 * 60 * 60, ge=60)
    artifact_max_bytes: int = Field(default=256 * 1024 * 1024, ge=16 * 1024 * 1024)
    max_text_length: int = Field(default=500, ge=1)
    max_concurrency: int = Field(default=1, ge=1, le=16)


class WebApiGenerateConfigModel(BaseModel):
    """Server-side defaults for ``POST /api/generate`` (persona-grounded
    one-shot text generation).

    ``model`` is the server-side default model spec, used when the client
    request does not carry one: a tag such as ``"primary"``/``"cheap"``, a
    concrete ``provider_id/model_name``, or a bare model name. Empty =
    resolve the ``primary`` tag, falling back to the default provider.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    model: str = ""


class WebAPIConfigModel(BaseModel):
    """WebAPI service configuration."""

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = False
    auth_token: SensitiveStr = ""
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    host: str = ""
    port: int = 0
    nodes: NodeProtocolConfigModel = NodeProtocolConfigModel()
    speech: WebApiSpeechConfigModel = WebApiSpeechConfigModel()
    generate: WebApiGenerateConfigModel = WebApiGenerateConfigModel()


class WebUIAuthConfigModel(BaseModel):
    """Browser WebUI authentication configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = True
    admin_password_hash: SensitiveStr = Field(
        default="",
        pattern=r"^$|^pbkdf2_sha256\$[1-9][0-9]*\$[^$]+\$[0-9a-fA-F]{64}$",
    )
    session_ttl_seconds: int = Field(default=3600, ge=60)
    login_rate_per_minute: int = Field(default=5, ge=0)
    bind_session_to_ip: bool = True


class WebUIConfigModel(BaseModel):
    """Browser WebUI configuration."""

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = True
    auth: WebUIAuthConfigModel = WebUIAuthConfigModel()


class MemoryRetrievalConfig(BaseModel):
    """Durable memory retrieval configuration."""

    model_config = ConfigDict(frozen=True, extra="allow")

    automatic_recall_enabled: bool = False
    fts_enabled: bool = True
    vector_enabled: bool = False
    hybrid_enabled: bool = True
    max_injected_items: int = Field(default=5, ge=0)
    max_injected_chars: int = Field(default=4000, ge=0)
    vector_backend: Literal["json", "sqlite-vec", "none"] = "json"
    # Soft-scope recall (Piece A2). When on, the memory cascade fills any
    # remaining budget with a global pass that admits ONLY ``sensitivity=
    # 'public'`` items from outside the current scope cascade — restricted
    # items never enter the result set (SQL-level ``sensitivity='public'``).
    # Default off: zero behavior change until backfill (A1) has softened
    # legacy ``private`` items to ``public``.
    soft_scope: bool = False
    # Intent-triggered cross-chat recall (A1, exploration §8 Step 2): the
    # agent-facing recall_cross_chat tool fuses public+portable memory items
    # with raw conversation turns via weighted RRF. Weights are keyed by
    # retrieval source type; unmapped sources default to 1.0.
    cross_chat_enabled: bool = True
    cross_chat_weights: dict[str, float] = Field(
        default_factory=lambda: {"memory": 1.0, "conversation_turns": 1.0}
    )


class MemoryEmbeddingConfig(BaseModel):
    """Durable memory embedding configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    model: str = ""
    dimensions: int = Field(default=0, ge=0)
    batch_size: int = Field(default=16, ge=1)
    embed_after_consolidation: bool = True


class MemoryConsolidationConfig(BaseModel):
    """Durable memory consolidation configuration."""

    model_config = ConfigDict(frozen=True, extra="allow")

    # Deprecated in V3: rule-based regex extraction has been retired in favor
    # of LLM dreaming. Kept as a no-op field for legacy YAML compatibility.
    rule_based_enabled: bool = False
    background_enabled: bool = True
    max_pending: int = Field(default=64, ge=1)
    max_pending_bytes: int = Field(default=8_388_608, ge=1)
    shutdown_timeout_seconds: float = Field(default=30.0, ge=0, allow_inf_nan=False)


class WorkingProfileConfig(BaseModel):
    """Deterministic per-turn Working Profile card (常驻名片).

    Injects exact address preferences and explicitly pinned person/chat cards
    into the dynamic tail (after conversation history, before active input)
    so the stable system prefix and Provider KV Cache remain intact.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = True
    max_chars: int = Field(default=800, ge=0, le=4000)
    max_addresses: int = Field(default=6, ge=0, le=20)
    max_pinned_items: int = Field(default=5, ge=0, le=20)


class MemoryConfig(BaseModel):
    """Memory subsystem configuration."""

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = True
    retrieval: MemoryRetrievalConfig = MemoryRetrievalConfig()
    working_profile: WorkingProfileConfig = WorkingProfileConfig()
    embedding: MemoryEmbeddingConfig = MemoryEmbeddingConfig()
    consolidation: MemoryConsolidationConfig = MemoryConsolidationConfig()


class KBAutoRecallConfig(BaseModel):
    """Lightweight KB auto-recall configuration (§3.1 trigger).

    When enabled, a small search runs across all KB collections before each
    agent turn and injects top results as context — like Memory does, but
    with stricter defaults (fewer items, fewer chars). Retrieval goes through
    the KnowledgeBasePlugin when loaded (hybrid: FTS + vector RRF fusion)
    and falls back to direct FTS otherwise.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = False
    max_items: int = Field(default=2, ge=0)
    max_chars: int = Field(default=2000, ge=0)
    # All retrieval modes report larger-is-better scores now (FTS returns
    # -bm25, hybrid returns weighted RRF). float('-inf') disables filtering.
    # Note the scales still differ per mode (BM25 ~0-20 vs RRF ~0.01-0.03),
    # so a finite threshold mostly makes sense once you know which mode your
    # deployment runs. Legacy configs that predate the direction fix may
    # carry negative values like -10.0: those now keep every positive-scored
    # hit, which is the safe no-op behavior.
    min_score: float = Field(default=float("-inf"))


class GroupContextConfig(BaseModel):
    """Observed group-chat context injection configuration."""

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = True
    max_messages: int = Field(default=20, ge=0)
    ttl_seconds: int = Field(default=900, ge=0)
    max_chars: int = Field(default=4000, ge=0)
    # Short ambient-message gap used to delimit the current group topic.
    # Unlike continuity_gap_seconds (bot dialogue), this scans group user
    # messages including observed-only turns. 0 disables topic segmentation.
    topic_gap_seconds: int = Field(default=300, ge=0)
    # Dialogue continuity gate for group chats (issue #37). When the gap
    # between the current trigger and the bot's previous dialogue turn
    # exceeds this threshold, the old dialogue is treated as a stale,
    # separate conversation and dropped from history (only the observed
    # context window is retained). 0 disables the gate. Group-only;
    # private chats always keep full history.
    continuity_gap_seconds: int = Field(default=1800, ge=0)


class IdentityAccountSeed(BaseModel):
    """A platform account to seed-link to a person at startup."""

    model_config = ConfigDict(frozen=True, extra="allow")

    channel: str
    account_type: str = "user"
    platform_account_id: str
    label: str = ""


class IdentityPersonSeed(BaseModel):
    """A person and their accounts, seeded from config (verification=config_seed)."""

    model_config = ConfigDict(frozen=True, extra="allow")

    person_id: str
    display_name: str = ""
    accounts: list[IdentityAccountSeed] = Field(default_factory=list)

    @model_validator(mode="after")
    def cross_channel_accounts(self) -> "IdentityPersonSeed":
        channels = [account.channel for account in self.accounts]
        if len(channels) != len(set(channels)):
            raise ValueError("a Person may only link one account per channel")
        return self


class IdentityConfig(BaseModel):
    """Person/account identity system (issue #7).

    Disabled by default: with ``enabled=False`` the resolver is a no-op and
    ``SessionContext`` carries empty identity fields, so existing behavior is
    unchanged. Seeded links are upserted (never deleted) at startup.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    people: list[IdentityPersonSeed] = Field(default_factory=list)


class MuteNoticeConfig(BaseModel):
    """Messages broadcast when a chat enters or leaves mute mode."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    offline: str = Field(default="Chat muted.", min_length=1, max_length=500)
    online: str = Field(default="Chat unmuted.", min_length=1, max_length=500)


class MuteConfig(BaseModel):
    """Persistent, chat-scoped suppression of inbound agent triggers."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    enabled: bool = False
    default_duration_seconds: int = Field(default=3600, ge=1, le=31_536_000)
    notice: MuteNoticeConfig = Field(default_factory=MuteNoticeConfig)


class PendingMessagesConfig(BaseModel):
    """Admission policy for messages received while a session is running."""

    model_config = ConfigDict(frozen=True)
    max_messages: int = Field(default=20, ge=1)
    ttl_seconds: float = Field(default=900.0, gt=0)
    mode: Literal["batch", "sequential"] = "batch"
    batch_max_messages: int = Field(default=6, ge=1)
    batch_max_chars: int = Field(default=4000, ge=1)


class RouterConfigModel(BaseModel):
    """Message router configuration."""

    model_config = ConfigDict(frozen=True, extra="allow")

    system_prompt: str = "You are a helpful assistant."
    max_history_turns: int = Field(default=200, ge=1)
    agent_enabled: bool = True
    group_time_slicing: bool = True
    group_max_active_runs: int = Field(default=4, ge=1, le=16)
    command_timeout_seconds: float = Field(default=30.0, ge=0)
    command_timeout_message: str = "Command timed out. Please try again later."
    reply_to_inbound: bool = True
    show_reasoning: bool = False
    # TODO: Check if 2000 chars is too small for reasoning traces.
    reasoning_max_chars: int = Field(default=2000, ge=0)
    enable_silent_reply: bool = True
    group_context: GroupContextConfig = GroupContextConfig()
    pending_messages: PendingMessagesConfig = Field(
        default_factory=PendingMessagesConfig
    )


class MotionPlannerConfigModel(BaseModel):
    """Server-side motion planning for Desktop DisplayPlan generation.

    When enabled, the agent pipeline calls a cheap LLM model to analyze the
    reply text and produce emotion/motion/voice tags per sentence. The result
    is attached to ``OutboundMessage.extra["display_plan"]`` and forwarded to
    the Desktop node via ``agent.message.completed`` events.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = False
    model_tag: str = Field(
        default="cheap", description="Model tag resolved via ModelRouter"
    )
    timeout_seconds: float = Field(default=15.0, ge=1.0, le=60.0)


RestartPolicy = Literal["no", "on-failure", "always"]
HealthCheckType = Literal["tcp_port", "none"]


class ProcessHealthCheckConfig(BaseModel):
    """Health probe for a supervised process.

    Phase 1 only supports ``tcp_port`` (open a TCP connection to ``host:port``
    and treat success as healthy). ``none`` disables probing entirely.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    type: HealthCheckType = "none"
    host: str = "127.0.0.1"
    port: int = Field(default=0, ge=0, le=65535)
    interval_seconds: float = Field(default=15.0, ge=0.1)
    timeout_seconds: float = Field(default=3.0, ge=0.1)
    unhealthy_after: int = Field(default=3, ge=1)
    start_period_seconds: float = Field(
        default=0.0,
        ge=0.0,
        description="Grace period after start during which failures are not counted.",
    )


class ProcessSpec(BaseModel):
    """One supervised process declaration.

    ``command`` is executed via the shell when ``shell`` is true, otherwise it
    is treated as the executable name and ``args`` as its argv list. Processes
    do NOT inherit the bot process environment; only a small whitelist
    (``PATH``, ``SYSTEMROOT`` on Windows, etc.) plus the user-declared ``env``
    is passed down.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    command: str
    args: list[str] = Field(default_factory=list)
    shell: bool = True
    env: dict[str, str] = Field(default_factory=dict)
    working_dir: str | None = None
    restart_policy: RestartPolicy | None = None
    health_check: ProcessHealthCheckConfig = Field(
        default_factory=ProcessHealthCheckConfig
    )
    depends_on: list[str] = Field(default_factory=list)
    shutdown_timeout_seconds: float | None = None
    startup_wait_seconds: float | None = None


class ProcessDefaultsConfig(BaseModel):
    """Supervisor-level defaults applied to every spec unless overridden.

    Per-spec overrides live directly on :class:`ProcessSpec`
    (``restart_policy``, ``shutdown_timeout_seconds``, ``startup_wait_seconds``).
    Backoff and circuit-breaker knobs have no per-spec counterpart because they
    govern the restart *loop*, not the process itself.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    restart_policy: RestartPolicy = "on-failure"
    backoff_initial_seconds: float = Field(default=1.0, ge=0.0)
    backoff_max_seconds: float = Field(default=60.0, ge=0.1)
    backoff_factor: float = Field(default=2.0, ge=1.0)
    restart_max_attempts: int = Field(
        default=0, ge=0, description="0 = unlimited; >0 trips circuit breaker"
    )
    restart_window_seconds: float = Field(
        default=300.0,
        ge=1.0,
        description="Sliding window for counting restart attempts",
    )
    shutdown_timeout_seconds: float = Field(default=10.0, ge=1.0)
    startup_wait_seconds: float = Field(default=0.0, ge=0.0)
    log_buffer_lines: int = Field(default=1000, ge=10)


class ProcessSupervisorConfig(BaseModel):
    """Top-level ``processes:`` configuration block.

    ``defaults`` apply to every spec; per-spec fields override them. Specs are
    keyed by process name (``[a-z0-9_-]+``), which must be unique across both
    config-declared and plugin-contributed processes.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    enabled: bool = True
    defaults: ProcessDefaultsConfig = Field(default_factory=ProcessDefaultsConfig)
    specs: dict[str, ProcessSpec] = Field(default_factory=dict)


class ExecutionConfig(BaseModel):
    """Local command protection shared by exec and cron scripts."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    memory_limit_mb: int = Field(default=512, ge=1, strict=True)
    startup_memory_mb: int = Field(default=128, ge=1, strict=True)
    max_concurrency: int = Field(default=4, ge=1, strict=True)
    min_available_memory_mb: int = Field(default=256, ge=0, strict=True)
    check_interval_seconds: float = Field(default=0.1, ge=0.01, le=1)
    max_output_bytes: int = Field(default=50_000, ge=1, strict=True)
    max_processes: int = Field(default=64, ge=1, strict=True)
    queue_timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    max_queued: int = Field(default=64, ge=1, strict=True)
    max_queued_per_owner: int = Field(default=8, ge=1, strict=True)
    default_timeout_seconds: float = Field(default=120.0, gt=0, allow_inf_nan=False)
    max_timeout_seconds: float = Field(default=900.0, gt=0, allow_inf_nan=False)
    runner_backend: Literal["python", "rust"] = "python"
    supervisor_backend: Literal["python", "rust"] = "python"
    supervisor_path: str = ""

    @model_validator(mode="after")
    def validate_timeout_order(self) -> "ExecutionConfig":
        if self.default_timeout_seconds > self.max_timeout_seconds:
            raise ValueError(
                "default_timeout_seconds must not exceed max_timeout_seconds"
            )
        return self


class PerformanceConfig(BaseModel):
    """Bounded, numeric telemetry for WebAPI-enabled instances."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = True
    persistent: bool = True
    interval_seconds: int = Field(default=10, ge=5, le=300)
    retention_hours: int = Field(default=168, ge=1, le=24 * 30)
    max_mib: int = Field(default=64, ge=8, le=128)


class Settings(BaseModel):
    """Main application settings."""

    model_config = ConfigDict(frozen=True, extra="allow")

    # Application
    app_name: str = "Nahida Bot"
    debug: bool = False
    log_level: str = "INFO"
    log_json: bool | None = None
    log_file: str | None = None
    log_file_level: str | None = None
    log_file_json: bool = True
    log_file_max_bytes: int = Field(default=10485760, ge=0)  # 10 MB; 0 = no rotation
    log_file_backup_count: int = Field(default=5, ge=0)  # 0 = keep no backups
    dependency_log_level: str = "WARNING"
    logger_levels: dict[str, str] = Field(default_factory=dict)

    # Server
    host: str = "127.0.0.1"
    port: int = 6185

    # Database
    db_path: str = "./data/nahida.db"

    # Workspace
    workspace_base_dir: str = "./data/workspace"

    # Dedicated virtualenv for exec'd / cron-spawned commands so model-authored
    # scripts never share (or mutate) the bot's own Python environment.
    # Empty string disables separation and inherits the bot environment.
    exec_venv_path: str = "./data/exec-venv"
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)

    # Plugins
    plugin_paths: list[str] = ["./plugins"]
    discover_builtin_channels: bool = True

    # Agent / Router
    system_prompt: str = "You are a helpful assistant."
    enable_silent_reply: bool = True

    # LLM providers. Dict keyed by provider id.
    providers: dict[str, ProviderEntryConfig] = {}
    default_provider: str = ""

    # Multimodal context
    multimodal: MultimodalConfig = MultimodalConfig()

    # Internal subsystem configs
    agent: AgentConfig = AgentConfig()
    agent_runtime: AgentRuntimeConfig = AgentRuntimeConfig()
    context: ContextConfig = ContextConfig()
    scheduler: SchedulerConfigModel = SchedulerConfigModel()
    router: RouterConfigModel = RouterConfigModel()
    mute: MuteConfig = Field(default_factory=MuteConfig)
    webapi: WebAPIConfigModel = WebAPIConfigModel()
    webui: WebUIConfigModel = WebUIConfigModel()
    performance: PerformanceConfig = PerformanceConfig()
    motion_planner: MotionPlannerConfigModel = MotionPlannerConfigModel()
    memory: MemoryConfig = MemoryConfig()
    kb_auto_recall: KBAutoRecallConfig = KBAutoRecallConfig()
    identity: IdentityConfig = IdentityConfig()
    authorization: AuthorizationConfig = Field(default_factory=AuthorizationConfig)
    processes: ProcessSupervisorConfig = ProcessSupervisorConfig()


def _interpolate_env(value: Any, env_map: dict[str, str | None]) -> Any:
    """Recursively interpolate ``${VAR}`` and ``${VAR:default}`` in config values."""
    if isinstance(value, str):
        if value.startswith("${") and value.endswith("}"):
            inner = value[2:-1]
            parts = inner.split(":", 1)
            env_var = parts[0]
            default = parts[1] if len(parts) > 1 else None
            resolved = env_map.get(env_var, os.environ.get(env_var, default))
            return resolved
        return value
    if isinstance(value, dict):
        return {k: _interpolate_env(v, env_map) for k, v in value.items()}
    if isinstance(value, list):
        return [_interpolate_env(v, env_map) for v in value]
    return value


DEFAULT_CONFIG_YAML = "config.yaml"
DEFAULT_ENV_PATH = ".env"


def find_config_yaml(explicit: str | None = None) -> str | None:
    """Resolve the YAML config path for a CLI run.

    Priority: explicit argument > ``NAHIDA_CONFIG`` env var > ``./config.yaml``
    if present in the current working directory. Returns None when nothing is
    found so callers can fall back to pure defaults.
    """
    if explicit:
        return explicit
    env_cfg = os.environ.get("NAHIDA_CONFIG")
    if env_cfg:
        return env_cfg
    if Path(DEFAULT_CONFIG_YAML).is_file():
        return DEFAULT_CONFIG_YAML
    return None


def find_env_path(explicit: str | None = None) -> str | None:
    """Resolve the ``.env`` path for a CLI run.

    Priority: explicit argument > ``ENV_PATH`` env var > ``./.env`` if present.
    Returns None when nothing is found.
    """
    if explicit:
        return explicit
    env_path = os.environ.get("ENV_PATH")
    if env_path:
        return env_path
    if Path(DEFAULT_ENV_PATH).is_file():
        return DEFAULT_ENV_PATH
    return None


def load_settings(
    config_yaml: str | None = None,
    env_path: str | None = None,
    **kwargs: Any,
) -> Settings:
    """Load application settings.

    Note: this function is *pure* — it does not auto-discover files. CLI
    entry points should resolve paths via :func:`find_config_yaml` and
    :func:`find_env_path` first so that ``./config.yaml`` and ``./.env`` are
    picked up automatically while keeping programmatic callers hermetic.
    """
    if config_yaml:
        with open(config_yaml, "r", encoding="utf-8") as f:
            yaml_config = yaml.safe_load(f)
    else:
        yaml_config = {}

    env_path_in_env = os.environ.get("ENV_PATH")
    if env_path_in_env:
        env_path = env_path_in_env

    env_config: dict[str, str | None] = {}
    if env_path:
        env_config = dict(dotenv_values(env_path))

    # Build env lookup: .env values take precedence over os.environ
    env_map = dict(os.environ) | env_config

    # Recursively interpolate ${VAR} and ${VAR:default} in all config values
    yaml_config = _interpolate_env(yaml_config, env_map)

    full_config = yaml_config | env_config | kwargs

    # Specially update log level if debug is True and log_level is not explicitly set
    if full_config.get("debug") and "log_level" not in kwargs:
        full_config["log_level"] = "DEBUG"

    return Settings(**full_config)


def load_settings_auto(
    config_yaml: str | None = None,
    env_path: str | None = None,
    **kwargs: Any,
) -> Settings:
    """Load settings with CLI-style auto-discovery of config.yaml and .env.

    Thin wrapper around :func:`load_settings` that resolves paths via
    :func:`find_config_yaml` and :func:`find_env_path` first. Intended for CLI
    entry points; programmatic callers should use :func:`load_settings` directly
    to stay hermetic.
    """
    return load_settings(
        config_yaml=find_config_yaml(config_yaml),
        env_path=find_env_path(env_path),
        **kwargs,
    )
