"""S1 — a shared session must observe the previous decision's commit."""

import asyncio
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from nahida_bot.scheduler.service import SchedulerService
from tests.test_pending_message_batch import SESSION_ID, _finish_runs, _publish
from tests.test_scheduler import _Agent, _Channel, _job, _make_service, _repo
from tests.test_session_slices import msg, scenario


@pytest.mark.parametrize("chat_type", ["private", "group"])
async def test_s1_main_cron_respects_registered_exclusive_chat(chat_type):
    engine, repo = await _repo()
    agent = _Agent()
    service = _make_service(engine, repo, agent=agent, channel=_Channel())
    job = replace(_job(), chat_type=chat_type, created_from_session_id="shared")
    tracker = service._runner.run_tracker
    stop = asyncio.Event()
    chat = asyncio.create_task(stop.wait())
    tracker.start("shared", chat, stop)
    submitted = asyncio.Event()

    async def fire():
        submitted.set()
        await service._execute_fire(job)

    cron = asyncio.create_task(fire())
    try:
        await submitted.wait()
        assert agent.calls == 0
        tracker.finish("shared", stop)
        await asyncio.wait_for(cron, 2)
        assert agent.calls == 1
        assert agent.last_kwargs["session_id"] == "shared"
    finally:
        tracker.finish("shared", stop)
        stop.set()
        cron.cancel()
        await asyncio.gather(chat, cron, return_exceptions=True)
        await engine.close()


@pytest.mark.timeout(8)
async def test_s1_done_is_not_commit_and_cancelled_waiter_does_not_block(monkeypatch):
    engine, repo = await _repo()
    agent = _Agent()
    service = _make_service(engine, repo, agent=agent, channel=_Channel())
    runner = service._runner
    job = replace(_job(), session_mode="named", session_name="shared")
    shared = f"{job.session_key}:cron:shared"
    committing, release = asyncio.Event(), asyncio.Event()
    reads = []
    version = 0
    prepare = runner._prepare_session_history

    async def read(runtime):
        reads.append((runtime.request.session_id, version))
        await prepare(runtime)

    async def persist(runtime, done):
        nonlocal version
        assert done.type == "done"
        if runtime.request.session_id == shared:
            committing.set()
            await release.wait()
            version += 1

    monkeypatch.setattr(runner, "_prepare_session_history", read)
    monkeypatch.setattr(runner, "_persist_session_run", persist)
    tasks = [asyncio.create_task(service._execute_fire(job))]
    try:
        await committing.wait()
        for label in ("cancelled", "next"):
            tasks.append(
                asyncio.create_task(
                    runner.run(user_message=label, session_id=shared, system_prompt="")
                )
            )
        # A different session can finish while the first one is committing.
        await asyncio.create_task(
            runner.run(user_message="hello", session_id="other", system_prompt="")
        )
        assert reads == [(shared, 0), ("other", 0)]
        tasks[1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[1]
        release.set()
        await asyncio.gather(tasks[0], tasks[2])
        assert reads == [(shared, 0), ("other", 0), (shared, 1)]
        assert agent.calls == 3
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.close()


async def test_s1_native_group_cron_can_decide_during_tools_but_not_during_model(
    monkeypatch,
):
    async with scenario(reply_first=False) as (
        model,
        _,
        router,
        bus,
        tracker,
        _,
        started,
        gates,
        _,
    ):
        model.model_gate.clear()
        await _publish(bus, msg("alice"))
        await model.model_started.wait()
        lane = tracker.get(SESSION_ID).work.lane
        queued = asyncio.Event()
        dispatch = lane._dispatch

        def observe():
            dispatch()
            if lane.queued:
                queued.set()

        monkeypatch.setattr(lane, "_dispatch", observe)
        service = SchedulerService(
            MagicMock(), runner=router._runner, channel_registry=router._channels
        )
        job = replace(
            _job(),
            chat_type="group",
            platform="test",
            created_by_user_id="bob",
            session_key=SESSION_ID,
            created_from_session_id=SESSION_ID,
        )
        cron = asyncio.create_task(service._execute_fire(job))
        try:
            await queued.wait()
            assert not model.got_b.is_set()
            model.model_gate.set()
            await started[0].wait()
            await cron
            assert model.got_b.is_set() and not gates[0].is_set()
            gates[0].set()
            await _finish_runs(router)
            assert model.peak == 1
        finally:
            cron.cancel()
            await asyncio.gather(cron, return_exceptions=True)
