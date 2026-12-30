"""SQLite database engine with async support."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from typing import Any

import aiosqlite

from nahida_bot.core.performance.events import observe


class DatabaseWriteLock:
    """Share reads, serialize writes, and remember the write owner."""

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._writer: asyncio.Task[Any] | None = None
        self._readers = 0
        self._waiting_writers = 0
        self._held_since: float | None = None

    async def acquire(self) -> bool:
        requested = perf_counter()
        task = asyncio.current_task()
        async with self._condition:
            self._waiting_writers += 1
            try:
                await self._condition.wait_for(
                    lambda: self._writer is None and self._readers == 0
                )
            except BaseException:
                self._waiting_writers -= 1
                self._condition.notify_all()
                raise
            self._waiting_writers -= 1
            self._writer = task
            self._held_since = perf_counter()
        observe("db_wait_ms", (self._held_since - requested) * 1000)
        return True

    async def release(self, *, failed: bool = False) -> None:
        async with self._condition:
            started, self._held_since = self._held_since, None
            self._writer = None
            self._condition.notify_all()
        if started is not None:
            observe("db_write_ms", (perf_counter() - started) * 1000, failed=failed)

    async def __aenter__(self) -> "DatabaseWriteLock":
        await self.acquire()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.release(failed=bool(exc and exc[0] is not None))

    def locked(self) -> bool:
        return self._writer is not None

    def owned_by_current_task(self) -> bool:
        return self._writer is not None and self._writer is asyncio.current_task()

    @asynccontextmanager
    async def read(self) -> AsyncIterator[None]:
        async with self._condition:
            await self._condition.wait_for(
                lambda: self._writer is None and self._waiting_writers == 0
            )
            self._readers += 1
        try:
            yield
        finally:
            async with self._condition:
                self._readers -= 1
                self._condition.notify_all()


_SCHEMA_MIGRATIONS = [
    # Migration 001: sessions, memory_turns, memory_keywords
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        workspace_id TEXT,
        created_at TEXT NOT NULL,
        last_active_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS memory_turns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '',
        metadata_json TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (session_id) REFERENCES sessions(session_id)
    );

    CREATE TABLE IF NOT EXISTS memory_keywords (
        turn_id INTEGER NOT NULL,
        keyword TEXT NOT NULL,
        FOREIGN KEY (turn_id) REFERENCES memory_turns(id)
    );

    CREATE INDEX IF NOT EXISTS idx_keywords_keyword
        ON memory_keywords(keyword);

    CREATE INDEX IF NOT EXISTS idx_turns_session_created
        ON memory_turns(session_id, created_at);
    """,
    # Migration 002: add metadata column to sessions
    """
    ALTER TABLE sessions ADD COLUMN metadata_json TEXT;
    """,
    # Migration 003: cron scheduled jobs
    """
    CREATE TABLE IF NOT EXISTS cron_jobs (
        job_id TEXT PRIMARY KEY,
        platform TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        session_key TEXT NOT NULL,
        prompt TEXT NOT NULL,
        mode TEXT NOT NULL,
        fire_at TEXT,
        interval_seconds INTEGER,
        max_runs INTEGER,
        run_count INTEGER NOT NULL DEFAULT 0,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        next_fire_at TEXT NOT NULL,
        last_fired_at TEXT,
        workspace_id TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_cron_active
        ON cron_jobs(is_active, next_fire_at);
    """,
    # Migration 004: cron claim/failure tracking
    """
    ALTER TABLE cron_jobs ADD COLUMN claimed_at TEXT;
    ALTER TABLE cron_jobs ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE cron_jobs ADD COLUMN last_error TEXT;

    CREATE INDEX IF NOT EXISTS idx_cron_claimable
        ON cron_jobs(is_active, claimed_at, next_fire_at);
    """,
    # Migration 005: active session overrides (survives restart)
    """
    CREATE TABLE IF NOT EXISTS active_sessions (
        chat_key TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    # Migration 006: agent orchestration background task ledger
    """
    CREATE TABLE IF NOT EXISTS background_tasks (
        task_id TEXT PRIMARY KEY,
        runtime TEXT NOT NULL,
        status TEXT NOT NULL,
        requester_session_id TEXT NOT NULL,
        child_session_id TEXT,
        parent_task_id TEXT,
        title TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        delivery_target_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        ended_at TEXT,
        error TEXT NOT NULL DEFAULT ''
    );

    CREATE INDEX IF NOT EXISTS idx_background_tasks_requester
        ON background_tasks(requester_session_id, created_at);

    CREATE INDEX IF NOT EXISTS idx_background_tasks_status
        ON background_tasks(status, updated_at);
    """,
    # Migration 007: cron expression support
    """
    ALTER TABLE cron_jobs ADD COLUMN cron_expression TEXT;
    """,
    # Migration 008: structured memory items with FTS5/BM25 index
    """
    CREATE TABLE IF NOT EXISTS memory_items (
        item_id TEXT PRIMARY KEY,
        scope_type TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        confidence REAL NOT NULL DEFAULT 1.0,
        importance REAL NOT NULL DEFAULT 0.5,
        sensitivity TEXT NOT NULL DEFAULT 'public',
        source TEXT NOT NULL DEFAULT 'plugin',
        evidence_json TEXT,
        metadata_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_memory_items_scope
        ON memory_items(scope_type, scope_id, status, updated_at);

    CREATE VIRTUAL TABLE IF NOT EXISTS memory_item_fts USING fts5(
        item_id UNINDEXED,
        scope_type UNINDEXED,
        scope_id UNINDEXED,
        title_index,
        content_index
    );

    CREATE TABLE IF NOT EXISTS memory_candidates (
        candidate_id TEXT PRIMARY KEY,
        scope_type TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        confidence REAL NOT NULL DEFAULT 0.5,
        evidence_json TEXT,
        metadata_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_memory_candidates_scope
        ON memory_candidates(scope_type, scope_id, status, updated_at);
    """,
    # Migration 009: memory embeddings for vector and hybrid retrieval
    """
    CREATE TABLE IF NOT EXISTS memory_embeddings (
        embedding_id TEXT PRIMARY KEY,
        item_id TEXT NOT NULL,
        provider_id TEXT NOT NULL,
        model TEXT NOT NULL,
        dimensions INTEGER NOT NULL,
        content_hash TEXT NOT NULL,
        embedding_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (item_id) REFERENCES memory_items(item_id),
        UNIQUE(item_id, provider_id, model, content_hash)
    );

    CREATE INDEX IF NOT EXISTS idx_memory_embeddings_model
        ON memory_embeddings(provider_id, model, dimensions);

    CREATE INDEX IF NOT EXISTS idx_memory_embeddings_item
        ON memory_embeddings(item_id);
    """,
    # Migration 010: cron session_mode (main vs isolated)
    """
    ALTER TABLE cron_jobs ADD COLUMN session_mode TEXT NOT NULL DEFAULT 'main';
    """,
    # Migration 011: chat_type column and session key migration audit log
    """
    ALTER TABLE cron_jobs ADD COLUMN chat_type TEXT NOT NULL DEFAULT '';

    CREATE TABLE IF NOT EXISTS session_key_migration_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        old_session_id TEXT NOT NULL,
        new_session_id TEXT,
        status TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    """,
    # Migration 012: session_name column for named cron session mode
    """
    ALTER TABLE cron_jobs ADD COLUMN session_name TEXT DEFAULT NULL;
    """,
    # Migration 013: outbound message delivery audit and cron ownership
    """
    CREATE TABLE IF NOT EXISTS message_deliveries (
        delivery_id TEXT PRIMARY KEY,
        target_chat_address TEXT NOT NULL,
        platform TEXT NOT NULL DEFAULT '',
        target_type TEXT NOT NULL DEFAULT '',
        target_id TEXT NOT NULL DEFAULT '',
        source_session_id TEXT NOT NULL DEFAULT '',
        source_chat_address TEXT NOT NULL DEFAULT '',
        source_user_id TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT '',
        delivery_mode TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        message_id TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL DEFAULT '',
        error TEXT NOT NULL DEFAULT '',
        metadata_json TEXT,
        created_at TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_message_deliveries_target_created
        ON message_deliveries(target_chat_address, created_at);

    CREATE INDEX IF NOT EXISTS idx_message_deliveries_source_session_created
        ON message_deliveries(source_session_id, created_at);

    CREATE INDEX IF NOT EXISTS idx_message_deliveries_source_created
        ON message_deliveries(source, created_at);

    ALTER TABLE cron_jobs ADD COLUMN created_by_user_id TEXT NOT NULL DEFAULT '';
    ALTER TABLE cron_jobs ADD COLUMN created_from_session_id TEXT NOT NULL DEFAULT '';
    ALTER TABLE cron_jobs ADD COLUMN created_from_chat_address TEXT NOT NULL DEFAULT '';
    """,
    # Migration 014: token usage event ledger
    """
    CREATE TABLE IF NOT EXISTS usage_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        session_id TEXT NOT NULL DEFAULT '',
        source_tag TEXT NOT NULL DEFAULT '',
        provider_id TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cached_tokens INTEGER NOT NULL DEFAULT 0,
        reasoning_tokens INTEGER NOT NULL DEFAULT 0,
        cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
        estimated INTEGER NOT NULL DEFAULT 0,
        estimated_cost REAL
    );

    CREATE INDEX IF NOT EXISTS idx_usage_timestamp
        ON usage_events(timestamp);

    CREATE INDEX IF NOT EXISTS idx_usage_provider
        ON usage_events(provider_id);

    CREATE INDEX IF NOT EXISTS idx_usage_session
        ON usage_events(session_id);
    """,
    # Migration 015: plugin key-value data store
    """
    CREATE TABLE IF NOT EXISTS plugin_data (
        plugin_id  TEXT    NOT NULL,
        key        TEXT    NOT NULL,
        value_json TEXT    NOT NULL DEFAULT '{}',
        created_at TEXT    NOT NULL,
        updated_at TEXT    NOT NULL,
        PRIMARY KEY (plugin_id, key)
    );

    CREATE INDEX IF NOT EXISTS idx_plugin_data_plugin
        ON plugin_data(plugin_id);
    """,
    # Migration 016: person/account identity (issue #7, Phase 0+1)
    """
    CREATE TABLE IF NOT EXISTS persons (
        person_id     TEXT    PRIMARY KEY,
        display_name  TEXT    NOT NULL DEFAULT '',
        status        TEXT    NOT NULL DEFAULT 'active',
        metadata_json TEXT    NOT NULL DEFAULT '{}',
        created_at    TEXT    NOT NULL,
        updated_at    TEXT    NOT NULL
    );

    CREATE TABLE IF NOT EXISTS person_accounts (
        account_key         TEXT    PRIMARY KEY,
        person_id           TEXT    NOT NULL REFERENCES persons(person_id) ON DELETE CASCADE,
        channel             TEXT    NOT NULL,
        account_type        TEXT    NOT NULL DEFAULT 'user',
        platform_account_id TEXT    NOT NULL,
        label               TEXT    NOT NULL DEFAULT '',
        status              TEXT    NOT NULL DEFAULT 'active',
        verification        TEXT    NOT NULL DEFAULT 'manual_link',
        linked_by           TEXT    NOT NULL DEFAULT '',
        linked_at           TEXT    NOT NULL,
        metadata_json       TEXT    NOT NULL DEFAULT '{}'
    );

    CREATE INDEX IF NOT EXISTS idx_person_accounts_person
        ON person_accounts(person_id, status);

    -- At most one active binding per (channel, account_type, platform_account_id).
    CREATE UNIQUE INDEX IF NOT EXISTS idx_person_accounts_unique_active
        ON person_accounts(channel, account_type, platform_account_id)
        WHERE status = 'active';

    CREATE TABLE IF NOT EXISTS account_observations (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        account_key     TEXT    NOT NULL,
        chat_address    TEXT    NOT NULL,
        display_name    TEXT    NOT NULL DEFAULT '',
        role_tags_json  TEXT,
        first_seen_at   TEXT    NOT NULL,
        last_seen_at    TEXT    NOT NULL,
        last_message_id TEXT    NOT NULL DEFAULT '',
        metadata_json   TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_account_observations_account
        ON account_observations(account_key, last_seen_at);

    CREATE INDEX IF NOT EXISTS idx_account_observations_chat
        ON account_observations(chat_address, last_seen_at);

    -- One row per (account, chat) so observation writes upsert on conflict.
    CREATE UNIQUE INDEX IF NOT EXISTS idx_account_observations_unique
        ON account_observations(account_key, chat_address);
    """,
    # Migration 017: memory tree columns (Phase 3b).
    # The ALTERs + index are applied idempotently by _ensure_memory_tree_columns
    # (run after _run_migrations) instead of inline here. Pure-SQL ALTER TABLE
    # has no IF NOT EXISTS and executescript() is not atomic (it commits before
    # running and isn't wrapped in a transaction), so an inline multi-ALTER
    # script would wedge the DB on a partial run: a crash after the first ALTER
    # leaves schema_version unchanged, and the next boot re-runs the script and
    # raises "duplicate column name". This no-op keeps the version count at 17
    # (no downgrade for DBs already at 17) while the columns are added safely.
    "SELECT 1;",
    # Migration 018: chat_metadata — observed chat/group names for fuzzy
    # name→ChatAddress lookup (find_chat tool). Populated best-effort from
    # inbound events at the router; observe-only, no live channel backfill.
    """
    CREATE TABLE IF NOT EXISTS chat_metadata (
        chat_address  TEXT PRIMARY KEY,
        platform      TEXT NOT NULL DEFAULT '',
        target_type   TEXT NOT NULL DEFAULT '',
        target_id     TEXT NOT NULL DEFAULT '',
        display_name  TEXT NOT NULL DEFAULT '',
        first_seen_at TEXT NOT NULL,
        last_seen_at  TEXT NOT NULL,
        metadata_json TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_chat_metadata_name
        ON chat_metadata(display_name);
    """,
    # Migration 019: canonical agent run ledger (agent-loop repair Phase 1).
    # Append-only, additive: best-effort dual-write of each agent run's
    # canonical event stream + execution receipts. No reader yet (replay/
    # projection is Phase 5); nothing here changes existing behaviour.
    """
    CREATE TABLE IF NOT EXISTS agent_runs (
        run_id                   TEXT PRIMARY KEY,
        session_id               TEXT,
        workspace_id             TEXT,
        provider_id              TEXT,
        model                    TEXT,
        api_family               TEXT,
        terminal_state           TEXT NOT NULL,
        completion_contract_json TEXT,
        trace_id                 TEXT,
        started_at               TEXT NOT NULL,
        ended_at                 TEXT,
        failure_code             TEXT,
        failure_detail           TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_agent_runs_session ON agent_runs(session_id, started_at);
    CREATE INDEX IF NOT EXISTS idx_agent_runs_trace   ON agent_runs(trace_id);

    CREATE TABLE IF NOT EXISTS agent_run_events (
        event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id       TEXT NOT NULL,
        sequence     INTEGER NOT NULL,
        event_type   TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        UNIQUE(run_id, sequence)
    );

    CREATE INDEX IF NOT EXISTS idx_agent_run_events_run ON agent_run_events(run_id, sequence);

    CREATE TABLE IF NOT EXISTS agent_execution_receipts (
        receipt_id          TEXT PRIMARY KEY,
        run_id              TEXT NOT NULL,
        call_id             TEXT NOT NULL,
        tool_name           TEXT NOT NULL,
        status              TEXT NOT NULL,
        verification_status TEXT NOT NULL,
        input_fingerprint   TEXT NOT NULL,
        evidence_json       TEXT NOT NULL,
        started_at          TEXT NOT NULL,
        finished_at         TEXT,
        UNIQUE(run_id, call_id)
    );

    CREATE INDEX IF NOT EXISTS idx_agent_receipts_run ON agent_execution_receipts(run_id);
    """,
    # Migration 020: cross-turn transcript replay (agent-loop repair Phase 5).
    # The ``transcript_json`` column itself is added idempotently in
    # ``_ensure_agent_runs_transcript_column`` (PRAGMA-guarded), mirroring the
    # Phase-3b memory-tree pattern, so a partial/crashed apply is recoverable
    # rather than wedging on a duplicate-column error. This entry exists to
    # bump ``schema_version`` so it reflects that Phase 5 has landed.
    """
    -- Phase 5 transcript replay: transcript_json added in post-migration guard.
    """,
    # Migration 021: auditable identity management (issue #7 Phase 4).
    """
    CREATE TABLE IF NOT EXISTS identity_audit_log (
        audit_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        action         TEXT NOT NULL,
        actor          TEXT NOT NULL,
        target_type    TEXT NOT NULL,
        target_id      TEXT NOT NULL,
        before_json    TEXT,
        after_json     TEXT,
        metadata_json  TEXT,
        created_at     TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_identity_audit_created
        ON identity_audit_log(created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_identity_audit_target
        ON identity_audit_log(target_type, target_id, created_at DESC);
    """,
    # Migration 022: sender_account_key on cron jobs for cron-triggered authz
    """
    ALTER TABLE cron_jobs ADD COLUMN sender_account_key TEXT NOT NULL DEFAULT '';
    """,
    # Migration 023: trusted terminal state + delivery idempotency on
    # background_tasks (issues #42, #41). terminal_state/terminal_reason
    # propagate the agent loop's authoritative terminal classification so
    # task ledgers cannot misclassify incomplete/failed runs as succeeded
    # based on a non-empty fallback text. delivered_at drives at-most-once
    # completion delivery.
    """
    -- Columns are added by the PRAGMA-guarded post-migration helper so a
    -- process interrupted between ALTER statements can recover on restart.
    """,
    # Migration 024: ChatGPT Codex OAuth token storage. One row per
    # configured codex provider (keyed by the providers.<id> string used in
    # config.yaml). Refresh tokens are long-lived secrets — keep them here
    # rather than in env/config so rotation does not require a restart.
    """
    CREATE TABLE IF NOT EXISTS codex_tokens (
        provider_id    TEXT    PRIMARY KEY,
        refresh_token  TEXT    NOT NULL,
        access_token   TEXT    NOT NULL DEFAULT '',
        expires_at     INTEGER NOT NULL DEFAULT 0,
        account_id     TEXT    NOT NULL DEFAULT '',
        created_at     TEXT    NOT NULL,
        updated_at     TEXT    NOT NULL
    );
    """,
    # Migration 025: Gateway-Node credentials. Only the token digest is stored;
    # plaintext credentials are returned once at issuance time.
    """
    CREATE TABLE IF NOT EXISTS node_tokens (
        token_id          TEXT PRIMARY KEY,
        node_id           TEXT NOT NULL,
        token_digest      TEXT NOT NULL,
        token_type        TEXT NOT NULL,
        created_at        REAL NOT NULL,
        expires_at        REAL NOT NULL DEFAULT 0,
        revoked           INTEGER NOT NULL DEFAULT 0,
        used              INTEGER NOT NULL DEFAULT 0,
        display_name      TEXT NOT NULL DEFAULT '',
        scope_json        TEXT NOT NULL DEFAULT '[]',
        actor_account_key TEXT NOT NULL DEFAULT '',
        conversation_id   TEXT NOT NULL DEFAULT ''
    );

    CREATE INDEX IF NOT EXISTS idx_node_tokens_node
        ON node_tokens(node_id, created_at);
    """,
    # Migration 026: credentials entered through ``nahida-bot auth login`` for
    # ordinary API-key providers. Codex keeps its richer refresh/access token
    # bundle in ``codex_tokens``; both stores are presented through one CLI.
    """
    CREATE TABLE IF NOT EXISTS provider_credentials (
        provider_id  TEXT PRIMARY KEY,
        auth_method  TEXT NOT NULL,
        secret       TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    );
    """,
    # Migration 027: opaque per-plugin secrets. Unlike plugin_data, this table
    # has no list API and only accepts strings, reducing accidental exposure.
    """
    CREATE TABLE IF NOT EXISTS plugin_secrets (
        plugin_id  TEXT NOT NULL,
        key        TEXT NOT NULL,
        secret     TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (plugin_id, key)
    );

    CREATE INDEX IF NOT EXISTS idx_plugin_secrets_plugin
        ON plugin_secrets(plugin_id);
    """,
    # Migration 028: CRON execution strategy. Columns are installed by the
    # PRAGMA-guarded post-migration helper so an interrupted multi-column ALTER
    # can recover safely. Existing jobs intentionally remain Agent jobs.
    """
    -- See DatabaseEngine._ensure_cron_executor_columns().
    """,
    # Migration 029: chat-scoped mute state survives /new and restarts.
    """
    CREATE TABLE IF NOT EXISTS chat_mutes (
        chat_address TEXT PRIMARY KEY,
        muted_until REAL NOT NULL,
        actor_account_key TEXT NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    # Migration 030: optional whole-job timeout; NULL inherits the scheduler
    # default. Installed by the guarded cron-column helper for safe retries.
    """
    -- See DatabaseEngine._ensure_cron_executor_columns().
    """,
    # Migration 031: pending cross-channel claims never participate in resolution.
    """
    CREATE TABLE IF NOT EXISTS identity_link_candidates (
        candidate_id TEXT PRIMARY KEY,
        requester_account TEXT NOT NULL,
        target_account TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        evidence_json TEXT NOT NULL,
        identity_snapshot_json TEXT NOT NULL,
        person_id TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        resolved_at TEXT NOT NULL DEFAULT ''
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_pending_pair
        ON identity_link_candidates(requester_account, target_account) WHERE status='pending';
    CREATE INDEX IF NOT EXISTS idx_memory_subject
        ON memory_items(json_extract(metadata_json,'$.attribution.subject.kind'), status);
    CREATE TRIGGER IF NOT EXISTS identity_cross_channel_insert
    BEFORE INSERT ON person_accounts
    WHEN NEW.status='active'
      AND NOT EXISTS (SELECT 1 FROM person_accounts WHERE account_key=NEW.account_key AND person_id=NEW.person_id AND status='active')
      AND EXISTS (SELECT 1 FROM person_accounts WHERE person_id=NEW.person_id AND channel=NEW.channel AND account_key!=NEW.account_key AND status='active')
    BEGIN SELECT RAISE(ABORT, 'a Person may only link different channels'); END;
    CREATE TRIGGER IF NOT EXISTS identity_cross_channel_update
    BEFORE UPDATE ON person_accounts
    WHEN NEW.status='active' AND (OLD.person_id!=NEW.person_id OR OLD.status!='active' OR OLD.channel!=NEW.channel)
      AND EXISTS (SELECT 1 FROM person_accounts WHERE person_id=NEW.person_id AND channel=NEW.channel AND account_key!=NEW.account_key AND status='active')
    BEGIN SELECT RAISE(ABORT, 'a Person may only link different channels'); END;
    """,
    # Migration 032: invalidate cached context after corrections or operator edits.
    """
    CREATE TABLE IF NOT EXISTS memory_revision (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        revision INTEGER NOT NULL DEFAULT 0
    );
    INSERT OR IGNORE INTO memory_revision(singleton, revision) VALUES (1, 0);
    CREATE TRIGGER IF NOT EXISTS memory_revision_insert
    AFTER INSERT ON memory_items
    WHEN json_extract(NEW.metadata_json, '$.replaces_item_id') IS NOT NULL
      OR COALESCE(json_array_length(NEW.metadata_json, '$.conflicts_with_item_ids'), 0)>0
    BEGIN UPDATE memory_revision SET revision=revision+1 WHERE singleton=1; END;
    CREATE TRIGGER IF NOT EXISTS memory_revision_update
    AFTER UPDATE OF content, status, sensitivity, metadata_json ON memory_items
    BEGIN UPDATE memory_revision SET revision=revision+1 WHERE singleton=1; END;
    CREATE TRIGGER IF NOT EXISTS memory_revision_delete
    AFTER DELETE ON memory_items
    BEGIN UPDATE memory_revision SET revision=revision+1 WHERE singleton=1; END;
    CREATE INDEX IF NOT EXISTS idx_memory_replaces
        ON memory_items(json_extract(metadata_json, '$.replaces_item_id'), status);
    CREATE INDEX IF NOT EXISTS idx_memory_preference
        ON memory_items(json_extract(metadata_json, '$.preference_key'), status);
    """,
    # Migration 033: M4 decision versions and dispatch evidence, no payloads.
    """
    CREATE TABLE IF NOT EXISTS coordination_decisions (
        commit_id TEXT PRIMARY KEY NOT NULL,
        session_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision >= 0),
        version INTEGER NOT NULL CHECK(version > 0),
        fingerprint TEXT NOT NULL,
        UNIQUE(session_id, version)
    );
    CREATE INDEX IF NOT EXISTS idx_coordination_task_revision
        ON coordination_decisions(session_id, task_id, revision);

    CREATE TABLE IF NOT EXISTS coordination_effects (
        scope TEXT NOT NULL,
        operation_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('unstarted', 'dispatching', 'confirmed', 'unknown')),
        receipt TEXT,
        PRIMARY KEY(scope, operation_id),
        CHECK((state = 'confirmed') = (receipt IS NOT NULL))
    );
    CREATE INDEX IF NOT EXISTS idx_coordination_pending
        ON coordination_effects(state) WHERE state IN ('dispatching', 'unknown');
    CREATE TABLE IF NOT EXISTS coordination_active_children (
        task_id TEXT PRIMARY KEY NOT NULL REFERENCES background_tasks(task_id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS coordination_turn_commits (
        commit_id TEXT PRIMARY KEY NOT NULL,
        fingerprint TEXT NOT NULL,
        turn_ids TEXT NOT NULL
    );
    """,
    # Migration 034: V3 converged memory visibility, subject, origin chat,
    # trust_tier, and pinned Working Profile flag. Columns, deterministic
    # one-time backfill, indexes, and revision trigger update are installed
    # idempotently by DatabaseEngine._ensure_memory_v3_columns() so partial
    # runs recover safely without duplicate-column errors.
    """
    -- See DatabaseEngine._ensure_memory_v3_columns().
    """,
]


class DatabaseEngine:
    """Async SQLite engine with schema migration support.

    TODO: Add ``__aenter__`` / ``__aexit__`` so callers can use
    ``async with DatabaseEngine(...) as db:`` for guaranteed connection
    cleanup on exception paths. Currently callers must remember to call
    ``close()`` manually.
    """

    def __init__(self, db_path: str | Path) -> None:
        """Create engine for given database path.

        Args:
            db_path: File path or ``":memory:"`` for transient databases.
        """
        self._db_path = str(db_path)
        self._db: aiosqlite.Connection | None = None
        self._write_lock = DatabaseWriteLock()

    @property
    def db(self) -> aiosqlite.Connection:
        """Return the active database connection.

        Raises:
            RuntimeError: If called before ``initialize()``.
        """
        if self._db is None:
            raise RuntimeError("Database engine is not initialized")
        return self._db

    @property
    def write_lock(self) -> DatabaseWriteLock:
        """Lock for serializing write operations."""
        return self._write_lock

    @asynccontextmanager
    async def write_transaction(
        self, *, guard: Callable[[], None] | None = None
    ) -> AsyncIterator[None]:
        """Own the write through commit or rollback, rechecking any revocable grant."""
        async with self.write_lock:
            db = self.db
            if db.in_transaction:
                raise RuntimeError("Cannot adopt an existing SQLite transaction")
            if guard is not None:
                guard()
            try:
                # Cancellation of an await does not stop a queued SQLite operation.
                # Include BEGIN itself and queue rollback behind any pending work.
                await self.execute("BEGIN IMMEDIATE")
                if guard is not None:
                    guard()
                yield
                # A grant can expire while SQL runs on the worker thread.
                # Once COMMIT is queued, cancellation cannot prove rollback.
                if guard is not None:
                    guard()
                await db.commit()
            except BaseException:
                rollback = asyncio.create_task(self._rollback_or_close(db))
                while not rollback.done():
                    try:
                        await asyncio.shield(rollback)
                    except asyncio.CancelledError:
                        continue
                rollback.result()
                raise

    async def _rollback_or_close(self, db: aiosqlite.Connection) -> None:
        try:
            await db.rollback()
        except BaseException:
            # Never let the next writer commit leftovers from a failed rollback.
            self._db = None
            await db.close()
            raise

    async def initialize(self) -> None:
        """Open the database connection and run pending migrations."""
        from nahida_bot.agent.storage.embedding import memory_embedding_hash

        self._db = await aiosqlite.connect(self._db_path)
        await self._db.create_function(
            "memory_embedding_hash", 2, memory_embedding_hash, deterministic=True
        )
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA foreign_keys=ON")
        await self._run_migrations()

    async def close(self) -> None:
        """Close the database connection."""
        if self._db is not None:
            await self._db.close()
            self._db = None

    @asynccontextmanager
    async def _read_guard(self) -> AsyncIterator[None]:
        # The shared aiosqlite connection exposes an active transaction to
        # every task using it. Readers therefore wait for the write owner to
        # commit or roll back; the owner itself keeps read-after-write access.
        if self._write_lock.owned_by_current_task():
            yield
            return
        async with self._write_lock.read():
            yield

    async def execute(
        self, sql: str, parameters: tuple[Any, ...] | None = None
    ) -> aiosqlite.Cursor:
        """Execute a single SQL statement."""
        async with self._read_guard():
            return await self.db.execute(sql, parameters or ())

    async def fetch_one(
        self, sql: str, parameters: tuple[Any, ...] | None = None
    ) -> aiosqlite.Row | None:
        """Execute a query and return the first row, or None."""
        async with self._read_guard():
            cursor = await self.db.execute(sql, parameters or ())
            return await cursor.fetchone()

    async def fetch_all(
        self, sql: str, parameters: tuple[Any, ...] | None = None
    ) -> list[aiosqlite.Row]:
        """Execute a query and return all matching rows."""
        async with self._read_guard():
            cursor = await self.db.execute(sql, parameters or ())
            return list(await cursor.fetchall())

    async def _run_migrations(self) -> None:
        """Apply pending schema migrations with version tracking."""
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
        )
        await self.db.commit()

        cursor = await self.db.execute("SELECT version FROM schema_version")
        row = await cursor.fetchone()
        current_version = int(row["version"]) if row else 0

        # Migration 034 has Python backfill logic. Never publish its version
        # via executescript(), which commits preceding transactions implicitly.
        for idx, migration_sql in enumerate(_SCHEMA_MIGRATIONS, start=1):
            if idx == 34:
                await self._ensure_memory_tree_columns()
                await self._ensure_memory_sensitivity_source_column()
                await self._ensure_memory_v3_columns()
                continue
            if idx <= current_version:
                continue
            await self.db.executescript(migration_sql)
            if idx == 1:
                await self.db.execute("INSERT INTO schema_version VALUES (1)")
            else:
                await self.db.execute("UPDATE schema_version SET version = ?", (idx,))
            await self.db.commit()

        await self._ensure_agent_runs_transcript_column()
        await self._ensure_background_task_delivery_columns()
        await self._ensure_cron_executor_columns()

    async def _ensure_memory_tree_columns(self) -> None:
        """Idempotently add the memory-tree columns + index to ``memory_items``.

        Each ``ALTER`` is guarded by ``PRAGMA table_info`` so a partial / crashed
        prior run is recoverable: only the missing columns are added, never
        raising "duplicate column name". The index uses ``IF NOT EXISTS``.
        """
        rows = await self.fetch_all("PRAGMA table_info(memory_items)")
        existing = {str(row["name"]) for row in rows}
        additions = [
            ("parent_id", "TEXT NOT NULL DEFAULT ''"),
            ("root_id", "TEXT NOT NULL DEFAULT ''"),
            ("node_type", "TEXT NOT NULL DEFAULT 'leaf'"),
            ("path", "TEXT NOT NULL DEFAULT ''"),
            ("source_id", "TEXT NOT NULL DEFAULT ''"),
        ]
        async with self.write_lock:
            for name, decl in additions:
                if name not in existing:
                    await self.db.execute(
                        f"ALTER TABLE memory_items ADD COLUMN {name} {decl}"
                    )
            await self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_items_tree "
                "ON memory_items(parent_id, root_id)"
            )
            await self.db.commit()

    async def _ensure_memory_sensitivity_source_column(self) -> None:
        """Idempotently add ``sensitivity_source`` to ``memory_items``.

        Tracks the provenance of ``sensitivity`` so the soft-scope backfill
        script can tell the legacy system default (``private``, written by old
        code that never classified sensitivity) apart from explicit/dream
        restrictions. Mirrors :meth:`_ensure_memory_tree_columns`
        (PRAGMA-guarded, additive).

        Legacy rows get ``sensitivity_source='default'``; the backfill script
        reinterprets those as the new soft default ``public``. This method does
        NOT mutate ``sensitivity`` — existing data is untouched at boot.
        """
        rows = await self.fetch_all("PRAGMA table_info(memory_items)")
        existing = {str(row["name"]) for row in rows}
        if "sensitivity_source" in existing:
            return
        async with self.write_lock:
            await self.db.execute(
                "ALTER TABLE memory_items ADD COLUMN sensitivity_source "
                "TEXT NOT NULL DEFAULT 'default'"
            )
            await self.db.commit()

    async def _ensure_memory_v3_columns(self) -> None:
        """Idempotently add V3 converged memory columns, backfill, and indexes.

        Additive schema 034: preserves all legacy columns (``scope_type``,
        ``scope_id``, ``sensitivity``, ``sensitivity_source``) while populating
        the single-source-of-truth 4-value ``visibility`` model, subject columns
        (``about_type``, ``about_id``), ``origin_chat_id``, ``trust_tier``, and
        ``pinned`` (Working Profile opt-in).
        """
        additions = [
            ("visibility", "TEXT NOT NULL DEFAULT 'shared'"),
            ("about_type", "TEXT NOT NULL DEFAULT 'unknown'"),
            ("about_id", "TEXT NOT NULL DEFAULT ''"),
            ("origin_chat_id", "TEXT NOT NULL DEFAULT ''"),
            ("trust_tier", "TEXT NOT NULL DEFAULT 'reported'"),
            ("pinned", "INTEGER NOT NULL DEFAULT 0"),
        ]
        async with self.write_transaction():
            existing = {
                row["name"]
                for row in await self.fetch_all("PRAGMA table_info(memory_items)")
            }
            for name, decl in additions:
                if name not in existing:
                    await self.db.execute(
                        f"ALTER TABLE memory_items ADD COLUMN {name} {decl}"
                    )
            # Earlier builds could record version 34 before the first UPDATE.
            # The repair index is installed only after a complete backfill.
            completed = await self.fetch_one(
                "SELECT 1 FROM sqlite_schema WHERE type='index' AND name='idx_memory_embedding_repair'"
            )
            if not completed or any(name not in existing for name, _ in additions):
                await self._backfill_memory_v3()
            await self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_items_visibility_origin "
                "ON memory_items(visibility, origin_chat_id, status)"
            )
            await self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_items_about "
                "ON memory_items(about_type, about_id, status)"
            )
            await self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_items_pinned "
                "ON memory_items(pinned, status) WHERE pinned = 1"
            )
            await self.db.execute("DROP TRIGGER IF EXISTS memory_revision_update")
            await self.db.execute(
                """
                CREATE TRIGGER memory_revision_update
                AFTER UPDATE OF content, status, sensitivity, visibility, pinned, metadata_json ON memory_items
                BEGIN UPDATE memory_revision SET revision=revision+1 WHERE singleton=1; END
                """
            )
            columns = await self.fetch_all("PRAGMA table_info(memory_embeddings)")
            if not any(row["name"] == "indexed" for row in columns):
                await self.db.execute(
                    "ALTER TABLE memory_embeddings ADD COLUMN indexed INTEGER NOT NULL DEFAULT 0"
                )
            await self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_embedding_repair "
                "ON memory_embeddings(provider_id, model, dimensions, created_at) WHERE indexed = 0"
            )
            await self.db.execute(
                "UPDATE schema_version SET version = 34 WHERE version = 33"
            )

    async def _backfill_memory_v3(self) -> None:
        """Repair legacy defaults without replacing explicit V3 decisions."""
        from nahida_bot.agent.memory.portability import metadata_is_portable
        from nahida_bot.agent.memory.visibility import (
            derive_about,
            derive_origin_chat_id,
            derive_trust_tier,
            derive_visibility,
        )

        async with self.db.execute(
            "SELECT item_id, scope_type, scope_id, sensitivity, source, metadata_json, "
            "origin_chat_id, about_type, about_id, visibility, trust_tier FROM memory_items "
            "WHERE (visibility='shared' AND origin_chat_id='' AND about_type='unknown' "
            "AND about_id='' AND trust_tier='reported' AND pinned=0) "
            "OR (sensitivity='secret_like' AND visibility!='secret') "
            "OR (sensitivity='private' AND visibility='shared')"
        ) as cursor:
            while rows := await cursor.fetchmany(256):
                batch = []
                for row in rows:
                    try:
                        raw = json.loads(row["metadata_json"] or "{}")
                    except (ValueError, TypeError):
                        raw = {}
                    meta = raw if isinstance(raw, dict) else {}
                    origin = derive_origin_chat_id(
                        explicit_origin=row["origin_chat_id"],
                        scope_type=row["scope_type"],
                        scope_id=row["scope_id"],
                        metadata=meta,
                    )
                    about, subject = derive_about(
                        explicit_type=row["about_type"],
                        explicit_id=row["about_id"],
                        metadata=meta,
                    )
                    visibility = derive_visibility(
                        scope_type=row["scope_type"],
                        scope_id=row["scope_id"],
                        sensitivity=row["sensitivity"],
                        origin_chat_id=origin,
                        portable=metadata_is_portable(meta),
                        relation=str(meta.get("relation", "")),
                        address_scope=str(meta.get("address_scope", "")),
                    )
                    trust = row["trust_tier"]
                    if trust == "reported":
                        trust = derive_trust_tier(
                            source=row["source"],
                            confidence_basis=str(meta.get("confidence_basis", "")),
                        )
                    batch.append(
                        (origin, about, subject, visibility, trust, row["item_id"])
                    )
                await self.db.executemany(
                    "UPDATE memory_items SET origin_chat_id=?, about_type=?, about_id=?, "
                    "visibility=?, trust_tier=? WHERE item_id=?",
                    batch,
                )

    async def _ensure_agent_runs_transcript_column(self) -> None:
        """Idempotently add ``transcript_json`` to ``agent_runs`` (Phase 5).

        PRAGMA-guarded so a partial/crashed prior run recovers: the column is
        added only if missing, never raising "duplicate column name". Mirrors
        :meth:`_ensure_memory_tree_columns`. Nullable: legacy runs and runs
        written while ``transcript_replay_enabled=false`` stay NULL.
        """
        rows = await self.fetch_all("PRAGMA table_info(agent_runs)")
        existing = {str(row["name"]) for row in rows}
        if "transcript_json" in existing:
            return
        async with self.write_lock:
            await self.db.execute(
                "ALTER TABLE agent_runs ADD COLUMN transcript_json TEXT"
            )
            await self.db.commit()

    async def _ensure_background_task_delivery_columns(self) -> None:
        """Idempotently add terminal and completion-delivery task columns.

        ``executescript`` commits before running a migration, so a process can
        be interrupted after any individual ``ALTER TABLE``. Guard every
        column with ``PRAGMA table_info`` to make that partial state recoverable.
        """
        rows = await self.fetch_all("PRAGMA table_info(background_tasks)")
        existing = {str(row["name"]) for row in rows}
        additions = [
            ("terminal_state", "TEXT NOT NULL DEFAULT ''"),
            ("terminal_reason", "TEXT NOT NULL DEFAULT ''"),
            ("delivery_claimed_at", "TEXT"),
            ("delivered_at", "TEXT"),
        ]
        async with self.write_lock:
            for name, decl in additions:
                if name not in existing:
                    await self.db.execute(
                        f"ALTER TABLE background_tasks ADD COLUMN {name} {decl}"
                    )
            await self.db.commit()

    async def _ensure_cron_executor_columns(self) -> None:
        """Idempotently add script-executor fields to ``cron_jobs``."""
        rows = await self.fetch_all("PRAGMA table_info(cron_jobs)")
        existing = {str(row["name"]) for row in rows}
        additions = [
            ("executor_type", "TEXT NOT NULL DEFAULT 'agent'"),
            ("script_command", "TEXT NOT NULL DEFAULT ''"),
            ("script_working_dir", "TEXT NOT NULL DEFAULT ''"),
            ("script_timeout_seconds", "INTEGER NOT NULL DEFAULT 30"),
            (
                "timeout_seconds",
                "INTEGER CHECK(timeout_seconds IS NULL OR timeout_seconds > 0)",
            ),
        ]
        async with self.write_lock:
            for name, declaration in additions:
                if name not in existing:
                    await self.db.execute(
                        f"ALTER TABLE cron_jobs ADD COLUMN {name} {declaration}"
                    )
            await self.db.commit()
