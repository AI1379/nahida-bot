"""M4.2: parent/child provenance, observation waits and cancellation closure.

Native-only cases use ``nahida_exec_native.TaskGraph``; with
``NAHIDA_REQUIRE_M4=1`` a missing native graph fails instead of skipping.
Default Python (``task_graph=None``) keeps its original path plus the fixed
terminal-state and queued-cancellation behaviour.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from nahida_bot.agent.loop import AgentRunResult
from nahida_bot.agent.orchestration import (
    AgentOrchestrator,
    LocalAgentRunExecutor,
    OrchestrationConfig,
    SQLiteBackgroundTaskStore,
    SubagentSpec,
)
from nahida_bot.agent.orchestration.models import AgentRunStatus
from nahida_bot.core.context import (
    AgentRunContext,
    SessionContext,
    current_agent_run,
    current_session,
)
from nahida_bot.db.engine import DatabaseEngine


def _session(session_id: str = "session-a") -> SessionContext:
    return SessionContext(platform="test", chat_id="chat", session_id=session_id)


def _load_task_graph():
    try:
        from nahida_exec_native import TaskGraph
    except ImportError:
        if os.environ.get("NAHIDA_REQUIRE_M4") == "1":
            raise
        return None
    return TaskGraph()


@pytest.fixture(params=["python", "native"])
def task_graph(request):
    if request.param == "python":
        return None
    graph = _load_task_graph()
    if graph is None:
        pytest.skip(
            "nahida_exec_native.TaskGraph is unavailable; "
            "set NAHIDA_REQUIRE_M4=1 to require it"
        )
    return graph


@pytest.fixture
def native_graph():
    graph = _load_task_graph()
    if graph is None:
        pytest.skip(
            "nahida_exec_native.TaskGraph is unavailable; "
            "set NAHIDA_REQUIRE_M4=1 to require it"
        )
    return graph


async def _make_orchestrator(tmp_path, task_graph, executor, **config):
    engine = DatabaseEngine(tmp_path / "tasks.sqlite3")
    await engine.initialize()
    orchestrator = AgentOrchestrator(
        executor=executor,
        task_store=SQLiteBackgroundTaskStore(engine),
        config=OrchestrationConfig(**config),
        task_graph=task_graph,
    )
    return orchestrator, engine


async def _eventually(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.005)


class _BlockingRunner:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, **kwargs):
        self.started.set()
        await self.release.wait()
        return AgentRunResult(final_response="done", terminal_state="completed")


class _FirstBlocksRunner:
    def __init__(self) -> None:
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()

    async def run(self, **kwargs):
        if "first-task" in kwargs["user_message"]:
            self.first_started.set()
            await self.release_first.wait()
        return AgentRunResult(final_response="ok", terminal_state="completed")


# --- integration through the real AgentOrchestrator -------------------------


async def test_stopping_target_does_not_cancel_observer(tmp_path, task_graph):
    runner = _BlockingRunner()
    service, engine = await _make_orchestrator(
        tmp_path, task_graph, LocalAgentRunExecutor(runner)
    )
    token = current_session.set(_session())
    try:
        child = await service.spawn_subagent(SubagentSpec(task="slow-task"))
        await asyncio.wait_for(runner.started.wait(), 2)
        observer = asyncio.create_task(service.wait_for_task(child.task_id))
        await asyncio.sleep(0)
        await service.stop_task("session-a", child.task_id)
        actual = await asyncio.wait_for(observer, 2)
        assert actual and actual.status == AgentRunStatus.CANCELLED
    finally:
        current_session.reset(token)
        await service.shutdown(timeout=0)
        await engine.close()


async def test_wait_timeout_only_ends_observation(tmp_path, task_graph) -> None:
    runner = _BlockingRunner()
    orchestrator, engine = await _make_orchestrator(
        tmp_path, task_graph, LocalAgentRunExecutor(runner)
    )
    token = current_session.set(_session())
    try:
        task = await orchestrator.spawn_subagent(SubagentSpec(task="slow-task"))
        await asyncio.wait_for(runner.started.wait(), 2)
        partial = await orchestrator.wait_for_task(task.task_id, timeout_seconds=0.01)
        assert partial is not None and partial.status == AgentRunStatus.RUNNING
        if task_graph is not None:
            assert task_graph.get(task.task_id)["status"] == "running"
        runner.release.set()
        finished = await orchestrator.wait_for_task(task.task_id, timeout_seconds=2)
        assert finished is not None and finished.status == AgentRunStatus.SUCCEEDED
        if task_graph is not None:
            state = task_graph.get(task.task_id)
            assert state["status"] == "succeeded" and state["waiting_for"] == []
    finally:
        current_session.reset(token)
        await orchestrator.shutdown(timeout=0)
        await engine.close()


async def test_stop_task_never_overwrites_old_terminal_state(
    tmp_path, task_graph
) -> None:
    class _DoneRunner:
        async def run(self, **kwargs):
            return AgentRunResult(
                final_response="already done", terminal_state="completed"
            )

    orchestrator, engine = await _make_orchestrator(
        tmp_path, task_graph, LocalAgentRunExecutor(_DoneRunner())
    )
    token = current_session.set(_session())
    try:
        task = await orchestrator.spawn_subagent(SubagentSpec(task="finished-task"))
        done = await orchestrator.wait_for_task(task.task_id, timeout_seconds=2)
        assert done is not None and done.status == AgentRunStatus.SUCCEEDED
        stopped = await orchestrator.stop_task("session-a", task.task_id)
        assert stopped is not None
        assert stopped.status == AgentRunStatus.SUCCEEDED
        assert stopped.error == "" and stopped.summary == "already done"
        stored = await orchestrator._task_store.get(task.task_id)
        assert stored is not None and stored.status == AgentRunStatus.SUCCEEDED
        if task_graph is not None:
            assert task_graph.get(task.task_id)["status"] == "succeeded"
            assert task_graph.stop(task.task_id, "session-a") == ("succeeded", [])
    finally:
        current_session.reset(token)
        await orchestrator.shutdown(timeout=0)
        await engine.close()


async def test_cancelled_queued_task_reclaims_registry_and_slot(
    tmp_path, task_graph
) -> None:
    runner = _FirstBlocksRunner()
    orchestrator, engine = await _make_orchestrator(
        tmp_path,
        task_graph,
        LocalAgentRunExecutor(runner),
        subagent_concurrency=1,
    )
    token = current_session.set(_session())
    try:
        first = await orchestrator.spawn_subagent(SubagentSpec(task="first-task"))
        await asyncio.wait_for(runner.first_started.wait(), 2)
        second = await orchestrator.spawn_subagent(SubagentSpec(task="queued-task"))
        await asyncio.sleep(0)
        queued_run = orchestrator._registry.get_by_task(second.task_id)
        assert queued_run is not None and queued_run.status == AgentRunStatus.QUEUED
        if task_graph is not None:
            assert task_graph.get(second.task_id)["status"] == "queued"

        stopped = await orchestrator.stop_task("session-a", second.task_id)
        assert stopped is not None and stopped.status == AgentRunStatus.CANCELLED
        # Cancelled while queued: no ghost run, no lingering slot, no execution.
        assert orchestrator._registry.get_by_task(second.task_id) is None
        assert queued_run.asyncio_task is not None
        assert queued_run.asyncio_task.done()
        assert all(
            run.task_id != second.task_id for run in orchestrator._registry.all_runs
        )
        if task_graph is not None:
            assert task_graph.get(second.task_id)["status"] == "cancelled"

        runner.release_first.set()
        first_done = await orchestrator.wait_for_task(first.task_id, timeout_seconds=2)
        assert first_done is not None and first_done.status == AgentRunStatus.SUCCEEDED

        third = await orchestrator.spawn_subagent(SubagentSpec(task="after-release"))
        third_done = await orchestrator.wait_for_task(third.task_id, timeout_seconds=2)
        assert third_done is not None
        assert third_done.status == AgentRunStatus.SUCCEEDED
        stored_second = await orchestrator._task_store.get(second.task_id)
        assert stored_second is not None
        assert stored_second.status == AgentRunStatus.CANCELLED
        assert stored_second.terminal_state == "cancelled"
    finally:
        current_session.reset(token)
        await orchestrator.shutdown(timeout=0)
        await engine.close()


async def test_wait_and_stop_protect_cross_session_scope(tmp_path, task_graph) -> None:
    runner = _BlockingRunner()
    orchestrator, engine = await _make_orchestrator(
        tmp_path, task_graph, LocalAgentRunExecutor(runner)
    )
    owner = current_session.set(_session("session-a"))
    try:
        task = await orchestrator.spawn_subagent(SubagentSpec(task="owned-task"))
        await asyncio.wait_for(runner.started.wait(), 2)
        current_session.reset(owner)
        owner = current_session.set(_session("session-b"))
        with pytest.raises(PermissionError):
            await orchestrator.wait_for_task(task.task_id, timeout_seconds=0.1)
        assert await orchestrator.stop_task("session-b", task.task_id) is None
        current_session.reset(owner)
        owner = current_session.set(_session("session-a"))
        # The foreign wait/stop changed nothing: the task is still running.
        still_running = await orchestrator.wait_for_task(
            task.task_id, timeout_seconds=0.01
        )
        assert still_running is not None
        assert still_running.status == AgentRunStatus.RUNNING
        if task_graph is not None:
            assert task_graph.get(task.task_id)["status"] == "running"
        runner.release.set()
        finished = await orchestrator.wait_for_task(task.task_id, timeout_seconds=2)
        assert finished is not None and finished.status == AgentRunStatus.SUCCEEDED
    finally:
        current_session.reset(owner)
        await orchestrator.shutdown(timeout=0)
        await engine.close()


async def test_attached_subagent_requires_rust_graph(tmp_path) -> None:
    orchestrator, engine = await _make_orchestrator(
        tmp_path, None, LocalAgentRunExecutor(_BlockingRunner())
    )
    token = current_session.set(_session())
    try:
        with pytest.raises(RuntimeError, match="Rust task graph"):
            await orchestrator.spawn_subagent(
                SubagentSpec(task="attached-work"), attached=True
            )
        assert await orchestrator.list_tasks("session-a") == []
    finally:
        current_session.reset(token)
        await orchestrator.shutdown(timeout=0)
        await engine.close()


# --- native-only orchestrator cases -----------------------------------------


class _CycleRunner:
    def __init__(self) -> None:
        self.orchestrator: AgentOrchestrator | None = None
        self.ids: dict[str, str] = {}
        self.a_started = asyncio.Event()
        self.b_started = asyncio.Event()
        self.b_done = asyncio.Event()
        self.cycle_error = ""

    async def run(self, **kwargs):
        if "task-a" in kwargs["user_message"]:
            self.a_started.set()
            await self.b_started.wait()
            assert self.orchestrator is not None
            await self.orchestrator.wait_for_task(self.ids["b"], timeout_seconds=5)
            return AgentRunResult(final_response="a saw b", terminal_state="completed")
        await self.a_started.wait()
        self.b_started.set()
        assert self.orchestrator is not None
        graph = self.orchestrator._task_graph
        await _eventually(
            lambda: self.ids["b"] in graph.get(self.ids["a"])["waiting_for"]
        )
        try:
            await self.orchestrator.wait_for_task(self.ids["a"], timeout_seconds=5)
        except ValueError as exc:
            self.cycle_error = str(exc)
        self.b_done.set()
        return AgentRunResult(final_response="b done", terminal_state="completed")


async def test_orchestrator_blocks_cross_task_wait_cycle(
    tmp_path, native_graph
) -> None:
    runner = _CycleRunner()
    orchestrator, engine = await _make_orchestrator(
        tmp_path, native_graph, LocalAgentRunExecutor(runner)
    )
    runner.orchestrator = orchestrator
    token = current_session.set(_session("parent-session"))
    try:
        task_a = await orchestrator.spawn_subagent(SubagentSpec(task="task-a"))
        task_b = await orchestrator.spawn_subagent(SubagentSpec(task="task-b"))
        runner.ids = {"a": task_a.task_id, "b": task_b.task_id}
        await asyncio.wait_for(runner.b_done.wait(), 5)
        assert "would_deadlock" in runner.cycle_error
        done_a = await orchestrator.wait_for_task(task_a.task_id, timeout_seconds=5)
        done_b = await orchestrator.wait_for_task(task_b.task_id, timeout_seconds=5)
        assert done_a is not None and done_a.status == AgentRunStatus.SUCCEEDED
        assert done_b is not None and done_b.status == AgentRunStatus.SUCCEEDED
        for task_id in (task_a.task_id, task_b.task_id):
            state = native_graph.get(task_id)
            assert state["status"] == "succeeded" and state["waiting_for"] == []
        assert native_graph.get(task_a.task_id)["parent_task_id"] is None
        assert native_graph.get(task_a.task_id)["requester_session_id"] == (
            "parent-session"
        )
    finally:
        current_session.reset(token)
        await orchestrator.shutdown(timeout=0)
        await engine.close()


class _ObserveRunner:
    def __init__(self) -> None:
        self.orchestrator: AgentOrchestrator | None = None
        self.target_id = ""
        self.target_started = asyncio.Event()
        self.release_target = asyncio.Event()
        self.observed = asyncio.Event()
        self.observed_status = ""

    async def run(self, **kwargs):
        if "target-task" in kwargs["user_message"]:
            self.target_started.set()
            await self.release_target.wait()
            return AgentRunResult(
                final_response="target done", terminal_state="completed"
            )
        orchestrator = self.orchestrator
        assert orchestrator is not None
        await self.target_started.wait()
        await _eventually(
            lambda: orchestrator._task_graph.get(self.target_id)["status"] == "running"
        )
        partial = await orchestrator.wait_for_task(self.target_id, timeout_seconds=0.01)
        assert partial is not None
        self.observed_status = partial.status.value
        self.observed.set()
        return AgentRunResult(
            final_response="observer done", terminal_state="completed"
        )


async def test_observation_edge_is_released_when_child_wait_times_out(
    tmp_path, native_graph
) -> None:
    runner = _ObserveRunner()
    orchestrator, engine = await _make_orchestrator(
        tmp_path, native_graph, LocalAgentRunExecutor(runner)
    )
    runner.orchestrator = orchestrator
    token = current_session.set(_session("parent-session"))
    try:
        target = await orchestrator.spawn_subagent(SubagentSpec(task="target-task"))
        runner.target_id = target.task_id
        await asyncio.wait_for(runner.target_started.wait(), 2)
        observer = await orchestrator.spawn_subagent(SubagentSpec(task="observer-task"))
        await asyncio.wait_for(runner.observed.wait(), 2)
        assert runner.observed_status == "running"
        state = native_graph.get(target.task_id)
        assert state["status"] == "running"
        observer_state = native_graph.get(observer.task_id)
        assert observer_state["waiting_for"] == []
        observer_done = await orchestrator.wait_for_task(
            observer.task_id, timeout_seconds=2
        )
        assert observer_done is not None
        assert observer_done.status == AgentRunStatus.SUCCEEDED
        runner.release_target.set()
        target_done = await orchestrator.wait_for_task(
            target.task_id, timeout_seconds=2
        )
        assert (
            target_done is not None and target_done.status == AgentRunStatus.SUCCEEDED
        )
        assert native_graph.get(target.task_id)["status"] == "succeeded"
    finally:
        current_session.reset(token)
        await orchestrator.shutdown(timeout=0)
        await engine.close()


class _AttachedTreeExecutor:
    def __init__(self) -> None:
        self.orchestrator: AgentOrchestrator | None = None
        self.parent_started = asyncio.Event()
        self.attached_started = asyncio.Event()
        self.background_started = asyncio.Event()
        self.release_background = asyncio.Event()
        self.release_parent = asyncio.Event()
        self.child_ids: dict[str, str] = {}

    async def run(self, run, payload):
        if "attached-child" in payload.user_message:
            self.attached_started.set()
            await asyncio.Event().wait()
        if "background-child" in payload.user_message:
            self.background_started.set()
            await self.release_background.wait()
            return AgentRunResult(
                final_response="background done", terminal_state="completed"
            )
        assert self.orchestrator is not None
        session_token = current_session.set(
            SessionContext(
                platform="agent",
                chat_id=run.task_id or run.run_id,
                session_id=run.session_id,
            )
        )
        run_token = current_agent_run.set(
            AgentRunContext(
                run_id=run.run_id,
                session_id=run.session_id,
                requester_session_id=payload.requester_session_id,
                depth=0,
                task_id=run.task_id,
            )
        )
        try:
            attached = await self.orchestrator.spawn_subagent(
                SubagentSpec(task="attached-child", notify_policy="silent"),
                attached=True,
            )
            background = await self.orchestrator.spawn_subagent(
                SubagentSpec(task="background-child", notify_policy="silent")
            )
            self.child_ids = {
                "attached": attached.task_id,
                "background": background.task_id,
            }
            self.parent_started.set()
            await self.release_parent.wait()
            return AgentRunResult(
                final_response="parent done", terminal_state="completed"
            )
        finally:
            current_agent_run.reset(run_token)
            current_session.reset(session_token)


async def test_attached_child_follows_parent_background_outlives_it(
    tmp_path, native_graph
) -> None:
    executor = _AttachedTreeExecutor()
    orchestrator, engine = await _make_orchestrator(tmp_path, native_graph, executor)
    executor.orchestrator = orchestrator
    token = current_session.set(_session("parent-session"))
    try:
        parent = await orchestrator.spawn_subagent(
            SubagentSpec(task="parent-task", notify_policy="silent")
        )
        await asyncio.wait_for(executor.parent_started.wait(), 2)
        await asyncio.wait_for(executor.attached_started.wait(), 2)
        await asyncio.wait_for(executor.background_started.wait(), 2)
        attached_id = executor.child_ids["attached"]
        background_id = executor.child_ids["background"]

        attached_info = native_graph.get(attached_id)
        background_info = native_graph.get(background_id)
        assert attached_info["parent_task_id"] == parent.task_id
        assert attached_info["attached"] is True
        assert background_info["parent_task_id"] == parent.task_id
        assert background_info["attached"] is False
        assert native_graph.get(parent.task_id)["parent_task_id"] is None

        stopped = await orchestrator.stop_task("parent-session", parent.task_id)
        assert stopped is not None and stopped.status == AgentRunStatus.CANCELLED
        await _eventually(
            lambda: orchestrator._registry.get_by_task(attached_id) is None
        )
        assert native_graph.get(parent.task_id)["status"] == "cancelled"
        assert native_graph.get(attached_id)["status"] == "cancelled"
        assert (await orchestrator._task_store.get(attached_id)).status == (
            AgentRunStatus.CANCELLED
        )
        # The independent background child keeps its own lifetime and outcome.
        assert native_graph.get(background_id)["status"] == "running"
        still_running = await orchestrator.wait_for_task(
            background_id, timeout_seconds=0.01
        )
        assert still_running is not None
        assert still_running.status == AgentRunStatus.RUNNING
        executor.release_background.set()
        finished = await orchestrator.wait_for_task(background_id, timeout_seconds=2)
        assert finished is not None and finished.status == AgentRunStatus.SUCCEEDED
        assert finished.summary == "background done"
        assert native_graph.get(background_id)["status"] == "succeeded"
        assert (await orchestrator._task_store.get(parent.task_id)).status == (
            AgentRunStatus.CANCELLED
        )
        assert (await orchestrator._task_store.get(background_id)).status == (
            AgentRunStatus.SUCCEEDED
        )
    finally:
        current_session.reset(token)
        await orchestrator.shutdown(timeout=0)
        await engine.close()


async def test_finishing_parent_closes_attached_child_background_survives(
    tmp_path, native_graph
) -> None:
    executor = _AttachedTreeExecutor()
    orchestrator, engine = await _make_orchestrator(tmp_path, native_graph, executor)
    executor.orchestrator = orchestrator
    token = current_session.set(_session("parent-session"))
    try:
        parent = await orchestrator.spawn_subagent(
            SubagentSpec(task="parent-task", notify_policy="silent")
        )
        await asyncio.wait_for(executor.parent_started.wait(), 2)
        await asyncio.wait_for(executor.attached_started.wait(), 2)
        await asyncio.wait_for(executor.background_started.wait(), 2)
        attached_id = executor.child_ids["attached"]
        background_id = executor.child_ids["background"]
        executor.release_parent.set()
        parent_done = await orchestrator.wait_for_task(
            parent.task_id, timeout_seconds=2
        )
        assert parent_done is not None
        assert parent_done.status == AgentRunStatus.SUCCEEDED
        await _eventually(
            lambda: orchestrator._registry.get_by_task(attached_id) is None
        )
        assert native_graph.get(parent.task_id)["status"] == "succeeded"
        assert native_graph.get(attached_id)["status"] == "cancelled"
        assert (await orchestrator._task_store.get(attached_id)).status == (
            AgentRunStatus.CANCELLED
        )
        assert native_graph.get(background_id)["status"] == "running"
        executor.release_background.set()
        background_done = await orchestrator.wait_for_task(
            background_id, timeout_seconds=2
        )
        assert background_done is not None
        assert background_done.status == AgentRunStatus.SUCCEEDED
    finally:
        current_session.reset(token)
        await orchestrator.shutdown(timeout=0)
        await engine.close()


# --- native TaskGraph contract ---------------------------------------------


def _seeded_graph(graph) -> None:
    graph.register("root", "s1", "s1:root", None, False)
    graph.register("attached", "s1", "s1:attached", "root", True)
    graph.register("background", "s1", "s1:background", "root", False)
    graph.register("leaf", "s1", "s1:leaf", "attached", True)


def test_native_graph_provenance_waits_and_deadlocks(native_graph) -> None:
    graph = native_graph
    _seeded_graph(graph)
    info = graph.get("attached")
    assert info == {
        "task_id": "attached",
        "requester_session_id": "s1",
        "session_id": "s1:attached",
        "parent_task_id": "root",
        "attached": True,
        "status": "queued",
        "waiting_for": [],
    }
    assert graph.get("missing") is None
    assert graph.start("root") is True
    with pytest.raises(ValueError, match="would_deadlock"):
        graph.wait("root", "root", "s1")
    assert graph.wait("root", "attached", "s1") == "queued"
    assert graph.get("root")["waiting_for"] == ["attached"]
    with pytest.raises(ValueError, match="would_deadlock"):
        graph.wait("attached", "root", "s1")
    assert graph.get("attached")["waiting_for"] == []
    with pytest.raises(PermissionError):
        graph.wait("root", "background", "s2")
    with pytest.raises(PermissionError):
        graph.stop("root", "s2")
    with pytest.raises(PermissionError):
        graph.register("forged", "s2", "s2:forged", "root", False)
    with pytest.raises(ValueError):
        graph.register("root", "s1", "s1:root", None, False)
    with pytest.raises(ValueError):
        graph.register("orphan", "s1", "s1:orphan", "missing", True)
    with pytest.raises(ValueError):
        graph.register("no-parent", "s1", "s1:no-parent", None, True)
    # A task holding the target's session cannot wait for it.
    graph.register("same-session", "s1", "s1:attached", None, False)
    with pytest.raises(ValueError, match="would_deadlock"):
        graph.wait("same-session", "attached", "s1")
    # Releasing only the observation leaves the target untouched.
    graph.release_wait("root", "attached")
    assert graph.get("root")["waiting_for"] == []
    assert graph.get("attached")["status"] == "queued"


def test_native_graph_cancellation_is_attached_only_and_terminal_first_wins(
    native_graph,
) -> None:
    graph = native_graph
    _seeded_graph(graph)
    for name in ("root", "attached", "background", "leaf"):
        assert graph.start(name) is True
    status, cancelled = graph.stop("root", "s1")
    assert status == "cancelled"
    assert sorted(cancelled) == ["attached", "leaf", "root"]
    assert graph.get("background")["status"] == "running"
    assert graph.start("root") is False
    assert graph.finish("background", "succeeded") == ("succeeded", [])
    # Late stop/finish never rewrite the recorded outcome.
    assert graph.stop("background", "s1") == ("succeeded", [])
    assert graph.finish("background", "failed") == ("succeeded", [])
    assert graph.get("background")["status"] == "succeeded"
    with pytest.raises(ValueError):
        graph.finish("background", "bogus")
    assert graph.wait(None, "background", "s1") == "succeeded"


def test_native_graph_finishing_parent_closes_attached_descendants(
    native_graph,
) -> None:
    graph = native_graph
    _seeded_graph(graph)
    status, cancelled = graph.finish("root", "succeeded")
    assert status == "succeeded"
    assert sorted(cancelled) == ["attached", "leaf"]
    assert graph.get("root")["status"] == "succeeded"
    assert graph.get("attached")["status"] == "cancelled"
    assert graph.get("leaf")["status"] == "cancelled"
    assert graph.get("background")["status"] == "queued"


def test_native_graph_terminal_records_are_bounded() -> None:
    graph = _load_task_graph()
    if graph is None:
        pytest.skip(
            "nahida_exec_native.TaskGraph is unavailable; "
            "set NAHIDA_REQUIRE_M4=1 to require it"
        )
    # TaskGraph retains the latest 256 terminal records, evicting oldest first.
    for index in range(257):
        name = f"t{index}"
        graph.register(name, "s1", f"s1:{name}", None, False)
        assert graph.start(name) is True
        assert graph.finish(name, "succeeded") == ("succeeded", [])
    assert graph.get("t0") is None
    assert graph.get("t1")["status"] == "succeeded"
    assert graph.get("t256")["status"] == "succeeded"
    # Active work is never evicted; only the oldest terminal record is.
    graph.register("live", "s1", "s1:live", None, False)
    assert graph.start("live") is True
    assert graph.finish("live", "failed") == ("failed", [])
    assert graph.get("live")["status"] == "failed"
    assert graph.get("t256")["status"] == "succeeded"
    assert graph.get("t1") is None
