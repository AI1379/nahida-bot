"""M4.1 — independent observations of D1 transactions and D2 dispatches."""

import asyncio
import multiprocessing
import os
import sqlite3
from contextlib import asynccontextmanager, closing

import pytest

from nahida_bot.db import engine as engine_module
from nahida_bot.db.engine import DatabaseEngine
from nahida_bot.db.repositories.coordination import (
    CoordinationConflict,
    CoordinationStore,
)

KEY = dict(scope="test", operation_id="segment-1", fingerprint="digest")
SEND = dict(**KEY, kind="send")
DECISION = dict(
    session_id="room",
    commit_id="commit-1",
    task_id="task",
    revision=2,
    expected_version=0,
    fingerprint="digest",
)


@asynccontextmanager
async def _open(path):
    engine = DatabaseEngine(path)
    try:
        await engine.initialize()
        yield engine
    finally:
        await engine.close()


async def test_schema_32_upgrade_and_old_reader_preserve_both_ledgers(
    tmp_path, monkeypatch
):
    path = tmp_path / "upgrade.db"
    migrations = engine_module._SCHEMA_MIGRATIONS
    old = migrations[:32]
    with monkeypatch.context() as patch:
        patch.setattr(engine_module, "_SCHEMA_MIGRATIONS", old)
        async with _open(path) as db:
            assert (await db.fetch_one("SELECT version FROM schema_version"))[0] == 32
            async with db.write_transaction():
                await db.execute(
                    "INSERT INTO sessions(session_id, created_at, last_active_at) "
                    "VALUES ('room', 'before', 'before')"
                )
            with pytest.raises(sqlite3.OperationalError, match="no such table"):
                await CoordinationStore(db).begin_effect(**SEND)
            assert not db.db.in_transaction

    async with _open(path) as db:
        store = CoordinationStore(db)
        assert await store.commit_decision(**DECISION) == 1
        assert (await store.begin_effect(**SEND)).fresh
        await store.confirm_effect(**KEY, receipt="ref")

    with monkeypatch.context() as patch:
        patch.setattr(engine_module, "_SCHEMA_MIGRATIONS", old)
        async with _open(path) as db:
            assert (await db.fetch_one("SELECT version FROM schema_version"))[0] == len(
                migrations
            )
            row = await db.fetch_one("SELECT * FROM sessions WHERE session_id='room'")
            assert tuple(row) == ("room", None, "before", "before", None)

    async with _open(path) as db:
        store = CoordinationStore(db)
        assert await store.version("room") == 1
        assert (await store.get_effect(**KEY)).receipt == "ref"


async def test_decision_replay_conflicts_and_revision_scope(tmp_path):
    async with _open(tmp_path / "db") as db:
        store = CoordinationStore(db)
        commit = store.commit_decision
        assert await store.version("room") == 0
        assert await commit(**DECISION) == 1
        for key, value in dict(
            session_id="other",
            task_id="new",
            revision=3,
            expected_version=1,
            fingerprint="other",
        ).items():
            with pytest.raises(CoordinationConflict):
                await commit(**{**DECISION, key: value})
        second = dict(DECISION, commit_id="second", expected_version=1)
        with pytest.raises(CoordinationConflict, match="revision"):
            await commit(**dict(second, revision=1))
        assert await commit(**second) == 2
        third = dict(second, commit_id="third", expected_version=2, revision=3)
        assert await commit(**third) == 3
        # The first response was lost, but newer commits already exist.
        assert await commit(**DECISION) == 1
        assert await store.version("room") == 3
        other_room = dict(DECISION, commit_id="fourth", session_id="other", revision=0)
        other_task = dict(
            DECISION, commit_id="fifth", expected_version=3, task_id="other", revision=0
        )
        assert await commit(**other_room) == 1
        assert await commit(**other_task) == 4


async def test_two_writers_and_many_callers_share_one_winner(tmp_path):
    path = tmp_path / "db"
    async with _open(path) as a, _open(path) as b:
        stores = [CoordinationStore(a), CoordinationStore(b)] * 8
        results = await asyncio.gather(*(s.commit_decision(**DECISION) for s in stores))
        assert results == [1] * len(stores)
        races = await asyncio.gather(
            *(
                s.commit_decision(
                    **dict(DECISION, commit_id=f"new-{i}", expected_version=1)
                )
                for i, s in enumerate(stores)
            ),
            return_exceptions=True,
        )
        assert races.count(2) == 1
        assert (
            sum(isinstance(r, CoordinationConflict) for r in races) == len(stores) - 1
        )
        received = []

        async def dispatch(store):
            effect = await store.begin_effect(**SEND)
            if effect.fresh:
                assert effect.attempt_id and effect.state == "dispatching"
                received.append("segment-1")
                await store.confirm_effect(
                    **KEY, receipt="ack", attempt_id=effect.attempt_id
                )
            else:
                assert effect.attempt_id is None

        await asyncio.gather(*(dispatch(s) for s in stores))
        assert received == ["segment-1"]
        with closing(sqlite3.connect(path)) as reader:
            assert reader.execute(
                "SELECT count(*) FROM coordination_decisions"
            ).fetchone() == (2,)
            assert reader.execute(
                "SELECT state, receipt FROM coordination_effects"
            ).fetchall() == [("confirmed", "ack")]


def _crash_after_send(directory):
    async def send():
        db = DatabaseEngine(directory / "db")
        await db.initialize()
        store = CoordinationStore(db)
        for segment in ("one", "two"):
            key = dict(KEY, operation_id=segment)
            if (await store.begin_effect(**key, kind="send")).fresh:
                with (directory / "received").open("a", encoding="utf-8") as channel:
                    channel.write(segment + "\n")
            if segment == "one":
                await store.confirm_effect(**key, receipt="ref-1")

    asyncio.run(send())
    os._exit(17)  # lose the second acknowledgement without closing SQLite


async def test_d2_process_crash_never_replays_unknown_or_confirmed(tmp_path):
    process = multiprocessing.get_context("spawn").Process(
        target=_crash_after_send, args=(tmp_path,)
    )
    process.start()
    try:
        await asyncio.to_thread(process.join, 15)
        assert process.exitcode == 17
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()
    async with _open(tmp_path / "db") as db:
        store = CoordinationStore(db)
        two = dict(KEY, operation_id="two")
        assert (await store.get_effect(**two)).state == "dispatching"
        assert await store.recover_pending() == 1
        assert await store.recover_pending() == 0
        for segment, state, receipt in [
            ("one", "confirmed", "ref-1"),
            ("two", "unknown", None),
        ]:
            result = await store.begin_effect(**dict(SEND, operation_id=segment))
            if result.fresh:
                with (tmp_path / "received").open("a", encoding="utf-8") as channel:
                    channel.write(segment + "\n")
            assert (result.fresh, result.state, result.receipt) == (
                False,
                state,
                receipt,
            )
        assert (tmp_path / "received").read_text(encoding="utf-8").splitlines() == [
            "one",
            "two",
        ]
        await store.confirm_effect(**two, receipt="ref-2")
        await store.confirm_effect(**two, receipt="ref-2")
        await store.unknown_effect(**two)
        with pytest.raises(CoordinationConflict):
            await store.confirm_effect(**two, receipt="wrong")
        assert (await store.get_effect(**two)).receipt == "ref-2"


async def test_only_current_unstarted_attempt_can_be_released(tmp_path):
    async with _open(tmp_path / "db") as db:
        store = CoordinationStore(db)
        assert await store.get_effect(**KEY) is None
        with pytest.raises(CoordinationConflict):
            await store.confirm_effect(**KEY, receipt="orphan")
        first = await store.begin_effect(**SEND)
        old = dict(KEY, attempt_id=first.attempt_id)
        assert not await store.abort_unstarted(**dict(old, fingerprint="other"))
        assert await store.abort_unstarted(**old)
        assert await store.recover_pending() == 0
        assert await store.get_effect(**KEY) is None
        for change in [dict(kind="script"), dict(fingerprint="new")]:
            with pytest.raises(CoordinationConflict):
                await store.begin_effect(**dict(SEND, **change))
        second = await store.begin_effect(**SEND)
        assert second.fresh and second.attempt_id != first.attempt_id
        assert not await store.abort_unstarted(**old)
        with pytest.raises(CoordinationConflict):
            await store.confirm_effect(**old, receipt="stale")
        with pytest.raises(CoordinationConflict):
            await store.unknown_effect(**old)
        current = dict(KEY, attempt_id=second.attempt_id)
        assert (await store.get_effect(**KEY)).state == "dispatching"
        await store.unknown_effect(**current)
        assert not await store.abort_unstarted(**current)
        assert not (await store.begin_effect(**SEND)).fresh
        await store.confirm_effect(**current, receipt="ref")
        assert not await store.abort_unstarted(**current)
        assert (await store.begin_effect(**dict(SEND, scope="other"))).fresh


@pytest.mark.parametrize("committed", [False, True])
async def test_d1_cancellation_before_or_after_commit(tmp_path, monkeypatch, committed):
    path = tmp_path / "db"
    async with _open(path) as db:
        store = CoordinationStore(db)
        commit = db.db.commit
        reached = asyncio.Event()

        async def pause():
            if committed:
                await commit()
            reached.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(db.db, "commit", pause)
            writer = asyncio.create_task(store.commit_decision(**DECISION))
            try:
                await asyncio.wait_for(reached.wait(), 3)
            finally:
                writer.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await writer
        assert not db.db.in_transaction and not db.write_lock.locked()
        await store.begin_effect(**SEND)  # unrelated write cannot commit leftovers
        with closing(sqlite3.connect(path)) as reader:
            assert reader.execute(
                "SELECT count(*) FROM coordination_decisions"
            ).fetchone() == (int(committed),)
        assert await store.commit_decision(**DECISION) == 1


async def test_failed_rollback_quarantines_connection(tmp_path, monkeypatch):
    async def fail():
        raise sqlite3.OperationalError("injected failure")

    path = tmp_path / "db"
    async with _open(path) as db:
        monkeypatch.setattr(db.db, "commit", fail)
        monkeypatch.setattr(db.db, "rollback", fail)
        with pytest.raises(sqlite3.OperationalError, match="injected"):
            await CoordinationStore(db).begin_effect(**SEND)
        assert not db.write_lock.locked()
        with pytest.raises(RuntimeError, match="not initialized"):
            await CoordinationStore(db).version("room")
    async with _open(path) as db:
        assert await CoordinationStore(db).get_effect(**KEY) is None


async def test_ignored_intent_never_authorizes_dispatch(tmp_path):
    async with _open(tmp_path / "db") as db:
        store = CoordinationStore(db)
        async with db.write_transaction():
            await db.execute(
                "CREATE TEMP TRIGGER reject_intent BEFORE INSERT ON coordination_effects "
                "BEGIN SELECT RAISE(IGNORE); END"
            )
        with pytest.raises(CoordinationConflict):
            await store.begin_effect(**SEND)
        assert await store.get_effect(**KEY) is None
        assert not db.db.in_transaction


async def test_recovery_only_retires_locally_owned_m4_children(tmp_path):
    from nahida_bot.agent.orchestration.models import (
        AgentRunStatus,
        BackgroundTask,
        TaskRuntime,
    )
    from nahida_bot.agent.orchestration.sqlite_task_store import (
        SQLiteBackgroundTaskStore,
    )

    path = tmp_path / "tasks.db"
    async with _open(path) as db:

        def task(key):
            return BackgroundTask(
                key,
                TaskRuntime.SUBAGENT,
                AgentRunStatus.QUEUED,
                "s",
                "child-" + key,
                None,
                "title",
            )

        legacy = SQLiteBackgroundTaskStore(db)
        live = SQLiteBackgroundTaskStore(db, coordinated=True)
        await legacy.create(task("legacy"))
        for key in ("queued", "running", "done"):
            await live.create(task(key))
        await live.update_status("running", AgentRunStatus.RUNNING)
        await live.update_status("done", AgentRunStatus.SUCCEEDED, terminal=True)
    async with _open(path) as db:
        await CoordinationStore(db).recover_pending()
        restored = SQLiteBackgroundTaskStore(db)
        assert (await restored.get("legacy")).status == AgentRunStatus.QUEUED
        assert (await restored.get("done")).status == AgentRunStatus.SUCCEEDED
        for key in ("queued", "running"):
            await restored.update_status(key, AgentRunStatus.SUCCEEDED, terminal=True)
            record = await restored.get(key)
            assert (
                record.status == AgentRunStatus.LOST
                and record.terminal_reason == "host_restarted"
            )
        assert not await db.fetch_all(
            "SELECT task_id FROM coordination_active_children"
        )


async def test_history_and_keywords_rollback_together_then_replay_by_key(tmp_path):
    from nahida_bot.agent.memory.models import ConversationTurn
    from nahida_bot.agent.memory.sqlite import SQLiteMemoryStore

    path = tmp_path / "history.db"
    turns = [
        ConversationTurn("user", "private question"),
        ConversationTurn("assistant", "private answer"),
    ]
    async with _open(path) as db:
        memory = SQLiteMemoryStore(db)
        await memory.ensure_session("chat")
        async with db.write_transaction():
            await db.execute(
                "CREATE TEMP TRIGGER interrupt_turn BEFORE INSERT ON memory_turns "
                "WHEN NEW.role='assistant' BEGIN SELECT RAISE(ABORT,'interrupted'); END"
            )
        with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
            await memory.commit_turns("chat", "key", turns)
        await CoordinationStore(db).begin_effect(**SEND)
        with closing(sqlite3.connect(path)) as reader:
            for table in (
                "memory_turns",
                "memory_keywords",
                "coordination_turn_commits",
            ):
                assert reader.execute(f"SELECT count(*) FROM {table}").fetchone() == (
                    0,
                )
        await db.execute("DROP TRIGGER interrupt_turn")
        ids = await memory.commit_turns("chat", "key", turns)
    async with _open(path) as db:
        memory = SQLiteMemoryStore(db)
        assert await memory.commit_turns("chat", "key", turns) == ids
        with pytest.raises(CoordinationConflict):
            await memory.commit_turns("chat", "key", turns[::-1])
        assert [r.turn_id for r in await memory.get_recent("chat")] == ids
        assert (await db.fetch_one("SELECT count(*) FROM memory_keywords"))[0] > 0
        assert "private" not in str(
            tuple(await db.fetch_one("SELECT * FROM coordination_turn_commits"))
        )
