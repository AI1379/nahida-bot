"""Replay the same arrivals and withdrawals through Python and the offline Rust lane."""

import asyncio
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from nahida_bot.core.task_runtime.slices import SessionLane, WorkItem


@pytest.fixture(scope="module")
def binary() -> Path:
    if "NAHIDA_LANE_REPLAY" in os.environ:
        path = Path(os.environ["NAHIDA_LANE_REPLAY"])
        assert path.is_file(), f"explicit replay program is missing: {path}"
        return path.resolve()
    target = Path(
        os.environ.get(
            "CARGO_TARGET_DIR", Path(__file__).resolve().parents[2] / "target"
        )
    )
    exe = "lane_replay.exe" if sys.platform == "win32" else "lane_replay"
    path = target / "debug" / "examples" / exe
    if not path.is_file():
        pytest.skip("build the lane_replay example or set NAHIDA_LANE_REPLAY")
    return path.resolve()


def replay(binary, steps, tmp_path):
    return subprocess.run(
        [str(binary)],
        input=json.dumps(steps),
        text=True,
        capture_output=True,
        timeout=10,
        cwd=tmp_path,
        check=False,
    )


async def compare(binary, tmp_path, arrivals, cancelled):
    """Hold one decision until every contender has queued. No timing-based order."""
    lane = SessionLane()
    steps, order = [], []

    def submit(label, owner, proactive=False):
        steps.append(dict(op="submit", task=label, owner=owner, proactive=proactive))
        return WorkItem(lane, str(owner), (str(label),), asyncio.Event(), proactive)

    async def decide(work):
        async with lane.decision(work) as granted:
            assert granted
            order.append(int(work.message_ids[0]))

    # Create real previous decisions, not fabricated decisions counters.
    parked = {}
    for label, owner, kind in arrivals:
        if kind == "resume":
            work = parked[label] = submit(label, owner)
            assert await work.acquire()
            order.append(label)
            await work.release()
            steps.extend([{"op": "take"}, {"op": "park"}])

    guard = submit(0, 0)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        async with lane.decision(guard) as granted:
            assert granted
            order.append(0)
            steps.append({"op": "take"})
            pending = {}
            for label, owner, kind in arrivals:
                if kind == "resume":
                    work = parked[label]
                    steps.append(dict(op="resume", task=label))
                else:
                    work = submit(label, owner, kind == "proactive")
                pending[label] = group.create_task(decide(work))
            await asyncio.sleep(0)
            assert lane.queued == len(arrivals)
            for label in cancelled:
                pending[label].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending[label]
                steps.append(dict(op="cancel", task=label))
            assert lane.queued == len(arrivals) - len(cancelled)
        steps.append({"op": "done"})
    assert lane.queued == 0
    for _ in range(len(arrivals) - len(cancelled)):
        steps.extend([{"op": "take"}, {"op": "done"}])
    steps.append({"op": "take"})
    result = replay(binary, steps, tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [*order, None], steps
    return order


async def test_rotation_resume_and_cancellation(binary, tmp_path):
    rows = [
        (1, 9, "proactive"),
        (2, 8, "resume"),
        (3, 1, "fresh"),
        (4, 1, "fresh"),
        (5, 2, "fresh"),
        (6, 3, "fresh"),
        (7, 4, "fresh"),
    ]
    assert await compare(binary, tmp_path, rows, [7]) == [2, 0, 3, 5, 2, 6, 4, 1]
    assert await compare(binary, tmp_path, rows, [1, 2, 3, 4, 5, 6, 7]) == [2, 0]


@pytest.mark.parametrize("seed", range(16))
async def test_mixed_arrivals(binary, tmp_path, seed):
    rng = random.Random(seed)
    arrivals = [
        (i, rng.randrange(6), rng.choice(["fresh", "fresh", "resume", "proactive"]))
        for i in range(1, 33)
    ]
    cancelled = rng.sample(range(1, 33), seed)
    await compare(binary, tmp_path, arrivals, cancelled)


def test_replay_rejects_invalid_or_unfinished_work(binary, tmp_path):
    start = dict(op="submit", task=1, owner=2, proactive=False)
    for trace in (
        [start],
        [start, start],
        [start, {"op": "take"}, {"op": "take"}],
        [{"op": "resume", "task": 1}],
    ):
        result = replay(binary, trace, tmp_path)
        assert result.returncode != 0 and not result.stdout
