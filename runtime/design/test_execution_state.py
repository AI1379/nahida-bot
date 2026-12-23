"""Offline policy model for docs/design/execution-state.md.

Inputs are normalized evidence, not raw supervisor replies. No bot imports,
subprocesses or user databases. The tiny SQLite schema only models the
one-shot claim/commit/restart boundary.
"""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from enum import Enum, auto
from itertools import product
from pathlib import Path

import pytest


class Proof(Enum):
    LOCAL = auto()  # no request write attempted
    DISPATCHED = auto()  # may have been sent; no trusted start evidence
    NOT_STARTED = auto()  # explicit negative acknowledgement
    STARTED = auto()  # no trusted terminal outcome
    SUCCEEDED = auto()
    FAILED = auto()


class Reason(Enum):
    RESOURCE = auto()
    INVALID = auto()
    STOP = auto()


class Cleanup(Enum):
    NO_LEASE = auto()
    PENDING = auto()
    CONFIRMED = auto()
    UNCONFIRMED = auto()


class Stop(Enum):
    NONE = auto()
    CANCEL = auto()
    JOB_DEADLINE = auto()


class LeaseAction(Enum):
    NONE = auto()
    RELEASE = auto()
    QUARANTINE = auto()


class Action(Enum):
    COMPLETE = auto()
    DEFER = auto()
    BLOCK = auto()
    FAIL_BEFORE_START = auto()
    FALLBACK_ONCE = auto()
    REVIEW = auto()


@dataclass(frozen=True)
class Snapshot:
    proof: Proof
    cleanup: Cleanup
    pre_start_reason: Reason | None = None

    def __post_init__(self) -> None:
        if self.cleanup is Cleanup.NO_LEASE and self.proof is not Proof.LOCAL:
            raise ValueError("A request cannot be dispatched without a lease")
        if self.pre_start_reason is not None and self.proof not in (
            Proof.LOCAL,
            Proof.NOT_STARTED,
        ):
            raise ValueError("Only a proven non-start can carry a pre-start reason")


class ExecAttempt:
    """One writer, explicit dispatch boundary, one immutable terminal snapshot."""

    def __init__(self) -> None:
        self._dispatched = False
        self._final: Snapshot | None = None

    def dispatch(self) -> None:
        if self._dispatched or self._final is not None:
            raise RuntimeError("Attempt already used")
        self._dispatched = True

    def finish(self, result: Snapshot) -> None:
        if self._final is not None and self._final != result:
            raise RuntimeError("Conflicting terminal evidence")
        if (result.proof is Proof.LOCAL) == self._dispatched:
            raise RuntimeError("Evidence contradicts the dispatch boundary")
        if result.cleanup is Cleanup.PENDING:
            raise RuntimeError("Settle or quarantine the lease before publishing")
        self._final = result

    def snapshot(self) -> Snapshot:
        if self._final is not None:
            return self._final
        proof = Proof.DISPATCHED if self._dispatched else Proof.LOCAL
        return Snapshot(proof, Cleanup.PENDING)


def settle_lease(cleanup: Cleanup) -> LeaseAction:
    """Called once at the end of bounded cleanup, including on cancellation."""
    if cleanup is Cleanup.NO_LEASE:
        return LeaseAction.NONE
    if cleanup is Cleanup.CONFIRMED:
        return LeaseAction.RELEASE
    return LeaseAction.QUARANTINE


def after_script(s: Snapshot, stop: Stop, *, fallback_allowed: bool) -> Action:
    """Only the SCRIPT phase may call this. Policy grants are external facts."""
    if s.proof is not Proof.LOCAL and s.cleanup is not Cleanup.CONFIRMED:
        return Action.REVIEW
    if s.proof is Proof.SUCCEEDED:
        return Action.COMPLETE
    if s.proof in (Proof.DISPATCHED, Proof.STARTED):
        return Action.REVIEW
    if s.proof in (Proof.LOCAL, Proof.NOT_STARTED):
        if s.pre_start_reason is Reason.INVALID:
            return Action.BLOCK
        if s.pre_start_reason is Reason.RESOURCE:
            return Action.DEFER
        if s.pre_start_reason is Reason.STOP:
            if stop is Stop.CANCEL:
                return Action.DEFER
            if stop is Stop.JOB_DEADLINE:
                return Action.FAIL_BEFORE_START
        return Action.REVIEW
    if s.proof is Proof.FAILED and stop is Stop.NONE and fallback_allowed:
        return Action.FALLBACK_ONCE
    return Action.REVIEW


def after_fallback(*, completion_confirmed: bool) -> Action:
    # Includes any required delivery. A lost acknowledgement is not confirmation.
    return Action.COMPLETE if completion_confirmed else Action.REVIEW


@pytest.mark.parametrize(
    "snapshot,stop,grant,expected,lease",
    [
        (
            Snapshot(Proof.LOCAL, Cleanup.NO_LEASE, Reason.RESOURCE),
            Stop.NONE,
            False,
            Action.DEFER,
            LeaseAction.NONE,
        ),
        (
            Snapshot(Proof.LOCAL, Cleanup.CONFIRMED, Reason.STOP),
            Stop.CANCEL,
            True,
            Action.DEFER,
            LeaseAction.RELEASE,
        ),
        (
            Snapshot(Proof.NOT_STARTED, Cleanup.CONFIRMED, Reason.INVALID),
            Stop.NONE,
            True,
            Action.BLOCK,
            LeaseAction.RELEASE,
        ),
        (
            Snapshot(Proof.LOCAL, Cleanup.NO_LEASE, Reason.STOP),
            Stop.JOB_DEADLINE,
            False,
            Action.FAIL_BEFORE_START,
            LeaseAction.NONE,
        ),
        (
            Snapshot(Proof.DISPATCHED, Cleanup.UNCONFIRMED),
            Stop.CANCEL,
            True,
            Action.REVIEW,
            LeaseAction.QUARANTINE,
        ),
        (
            Snapshot(Proof.STARTED, Cleanup.CONFIRMED),
            Stop.CANCEL,
            True,
            Action.REVIEW,
            LeaseAction.RELEASE,
        ),
        (
            Snapshot(Proof.SUCCEEDED, Cleanup.UNCONFIRMED),
            Stop.NONE,
            True,
            Action.REVIEW,
            LeaseAction.QUARANTINE,
        ),
        (
            Snapshot(Proof.SUCCEEDED, Cleanup.CONFIRMED),
            Stop.CANCEL,
            False,
            Action.COMPLETE,
            LeaseAction.RELEASE,
        ),
        (
            Snapshot(Proof.FAILED, Cleanup.CONFIRMED),
            Stop.NONE,
            True,
            Action.FALLBACK_ONCE,
            LeaseAction.RELEASE,
        ),
        (
            Snapshot(Proof.FAILED, Cleanup.CONFIRMED),
            Stop.NONE,
            False,
            Action.REVIEW,
            LeaseAction.RELEASE,
        ),
        (
            Snapshot(Proof.FAILED, Cleanup.CONFIRMED),
            Stop.JOB_DEADLINE,
            True,
            Action.REVIEW,
            LeaseAction.RELEASE,
        ),
    ],
)
def test_examples(snapshot, stop, grant, expected, lease):
    assert after_script(snapshot, stop, fallback_allowed=grant) is expected
    assert settle_lease(snapshot.cleanup) is lease


def test_all_normalized_inputs():
    """Check both safety and progress across the entire bounded input space."""
    checked = 0
    for proof, cleanup, reason, stop, grant in product(
        Proof, Cleanup, [None, *Reason], Stop, [False, True]
    ):
        if proof is not Proof.LOCAL and cleanup is Cleanup.NO_LEASE:
            continue
        if proof not in (Proof.LOCAL, Proof.NOT_STARTED) and reason is not None:
            continue
        action = after_script(
            Snapshot(proof, cleanup, reason), stop, fallback_allowed=grant
        )
        checked += 1
        if action in (Action.DEFER, Action.FAIL_BEFORE_START):
            assert proof in (Proof.LOCAL, Proof.NOT_STARTED)
        if proof in (Proof.DISPATCHED, Proof.STARTED):
            assert action is Action.REVIEW
        assert (action is Action.COMPLETE) == (
            proof is Proof.SUCCEEDED and cleanup is Cleanup.CONFIRMED
        )
        assert (action is Action.FALLBACK_ONCE) == (
            proof is Proof.FAILED
            and cleanup is Cleanup.CONFIRMED
            and stop is Stop.NONE
            and grant
        )
        if cleanup in (Cleanup.PENDING, Cleanup.UNCONFIRMED):
            assert settle_lease(cleanup) is LeaseAction.QUARANTINE
    assert checked == 240


def test_fallback_has_no_path_back_to_script():
    assert after_fallback(completion_confirmed=True) is Action.COMPLETE
    assert after_fallback(completion_confirmed=False) is Action.REVIEW


def test_attempt_never_rewinds_or_accepts_conflicting_results():
    attempt = ExecAttempt()
    attempt.dispatch()
    with pytest.raises(RuntimeError):
        attempt.dispatch()
    with pytest.raises(RuntimeError):
        attempt.finish(Snapshot(Proof.LOCAL, Cleanup.CONFIRMED, Reason.STOP))
    receipt = Snapshot(Proof.SUCCEEDED, Cleanup.CONFIRMED)
    attempt.finish(receipt)
    attempt.finish(receipt)
    with pytest.raises(RuntimeError):
        attempt.finish(Snapshot(Proof.FAILED, Cleanup.CONFIRMED))
    assert attempt.snapshot() == receipt


async def _cancelled_run(
    attempt: ExecAttempt,
    dispatched: asyncio.Event,
    collecting: asyncio.Event,
    reply: asyncio.Future[Snapshot],
) -> None:
    """A controlled stand-in for a command already on the pipe.

    The test owns the reply gate. In production the collector must also
    bound its own waits and map teardown errors to unresolved evidence.
    """
    attempt.dispatch()
    dispatched.set()
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        collecting.set()
        while not reply.done():
            try:
                await asyncio.shield(reply)
            except asyncio.CancelledError:
                continue
            except ValueError:
                break
        try:
            snapshot = reply.result()
        except ValueError:
            snapshot = Snapshot(Proof.DISPATCHED, Cleanup.UNCONFIRMED)
        attempt.finish(snapshot)
        raise


@pytest.mark.asyncio
async def test_deadline_converts_original_cancellation_and_keeps_evidence():
    attempt = ExecAttempt()
    loop = asyncio.get_running_loop()
    reply = loop.create_future()
    reply.set_result(Snapshot(Proof.STARTED, Cleanup.CONFIRMED))
    with pytest.raises(TimeoutError):
        # Expire on the next event-loop turn without a wall-clock sleep.
        async with asyncio.timeout_at(loop.time()):
            await _cancelled_run(attempt, asyncio.Event(), asyncio.Event(), reply)
    assert attempt.snapshot() == Snapshot(Proof.STARTED, Cleanup.CONFIRMED)


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_second_cancel_does_not_erase_a_success_or_invent_a_non_start(valid):
    attempt = ExecAttempt()
    dispatched, collecting = asyncio.Event(), asyncio.Event()
    reply = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(_cancelled_run(attempt, dispatched, collecting, reply))
    await dispatched.wait()
    task.cancel("shutdown")
    await collecting.wait()
    task.cancel("shutdown again")
    await asyncio.sleep(0)
    assert not task.done() and not reply.cancelled()
    if valid:
        reply.set_result(Snapshot(Proof.SUCCEEDED, Cleanup.CONFIRMED))
    else:
        reply.set_exception(ValueError("truncated reply"))
    with pytest.raises(asyncio.CancelledError, match="^shutdown$"):
        await task
    snapshot = attempt.snapshot()
    assert settle_lease(snapshot.cleanup) is (
        LeaseAction.RELEASE if valid else LeaseAction.QUARANTINE
    )
    assert after_script(snapshot, Stop.CANCEL, fallback_allowed=True) is (
        Action.COMPLETE if valid else Action.REVIEW
    )


# A temporary, reduced cron_jobs table. One process owns the writer. Times
# are distinct symbolic values so that the SQL comparison is easy to inspect.
_SCHEMA = """
CREATE TABLE cron_jobs (
    job_id TEXT PRIMARY KEY, created_at TEXT, executor_type TEXT,
    is_active INTEGER, next_fire_at TEXT, claimed_at TEXT,
    run_count INTEGER, failure_count INTEGER, last_error TEXT, last_fired_at TEXT
)
"""
_CLAIM = """
UPDATE cron_jobs SET claimed_at = :token
WHERE job_id = 'job' AND is_active = 1 AND claimed_at IS NULL AND next_fire_at = 'due'
"""
_COMPLETE = """
UPDATE cron_jobs
SET is_active = 0, claimed_at = NULL, last_fired_at = 'finished',
    next_fire_at = 'finished', run_count = run_count + 1,
    failure_count = 0, last_error = NULL
WHERE job_id = 'job' AND created_at = 'created'
  AND executor_type = 'script_then_agent' AND is_active = 1
  AND next_fire_at = 'due' AND claimed_at = :token
"""
_RECOVER = """
UPDATE cron_jobs
SET is_active = 0, claimed_at = NULL, last_error = 'script_recovery_required'
WHERE executor_type = 'script_then_agent' AND claimed_at IS NOT NULL
"""


def seed(db: sqlite3.Connection) -> None:
    with db:
        db.execute(_SCHEMA)
        db.execute(
            """INSERT INTO cron_jobs VALUES
               ('job','created','script_then_agent',1,'due',NULL,0,2,NULL,NULL)"""
        )


@pytest.mark.parametrize(
    "cut,expected",
    [
        ("claim_uncommitted", (1, 0, 2, None)),
        ("claimed", (0, 0, 2, "script_recovery_required")),
        ("completion_uncommitted", (0, 0, 2, "script_recovery_required")),
        ("completion_committed", (0, 1, 0, None)),
    ],
)
def test_reopen_at_commit_boundaries(tmp_path: Path, cut: str, expected: tuple):
    path = tmp_path / "model.db"
    token = {"token": "first"}
    with closing(sqlite3.connect(path)) as db:
        seed(db)
        assert db.execute(_CLAIM, token).rowcount == 1
        if cut != "claim_uncommitted":
            db.commit()
        if cut.startswith("completion_"):
            assert db.execute(_COMPLETE, token).rowcount == 1
        if cut == "completion_committed":
            db.commit()
        # Closing the connection discards only outstanding changes.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(_RECOVER)
        assert db.execute(_RECOVER).rowcount == 0
        assert db.execute(_COMPLETE, token).rowcount == 0
        assert (
            db.execute(
                "SELECT is_active, run_count, failure_count, last_error FROM cron_jobs"
            ).fetchone()
            == expected
        )
        assert db.execute(_CLAIM, {"token": "next"}).rowcount == int(
            cut == "claim_uncommitted"
        )


def test_old_claim_and_duplicate_completion_cannot_change_counts():
    with closing(sqlite3.connect(":memory:")) as db:
        seed(db)
        with db:
            db.execute(_CLAIM, {"token": "first"})
            # A confirmed pre-start deferral preserves the scheduled time.
            db.execute(
                "UPDATE cron_jobs SET claimed_at = NULL WHERE claimed_at = 'first'"
            )
            assert db.execute(_CLAIM, {"token": "second"}).rowcount == 1
            assert db.execute(_COMPLETE, {"token": "first"}).rowcount == 0
            assert db.execute(_COMPLETE, {"token": "second"}).rowcount == 1
            assert db.execute(_COMPLETE, {"token": "second"}).rowcount == 0
            assert db.execute("SELECT run_count FROM cron_jobs").fetchone() == (1,)
