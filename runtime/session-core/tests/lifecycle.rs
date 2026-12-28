//! Safety assertions independent of the Python implementation and replay adapter.
use nahida_session_core::{
    Coordinator, Error, Input, Lane, Mode, Outcome, OwnerId, Phase, Receipt, RequestId, SessionId,
    Slice, Stop,
};

fn input(n: u64) -> Input {
    Input {
        owner: OwnerId(n),
        requests: vec![RequestId(n)],
        proactive: false,
        deadline: 100,
    }
}

fn grant(lane: &mut Lane) -> Slice {
    lane.grant().unwrap().unwrap()
}

#[test]
fn shared_session_is_exclusive_through_commit_but_not_across_sessions() {
    let mut host = Coordinator::new(1, 2, 4);
    let a = host.open(SessionId(7), Mode::WholeTurn).unwrap();
    let cron = host.open(SessionId(7), Mode::WholeTurn).unwrap();
    assert_eq!(a, cron);
    assert_eq!(host.open(SessionId(7), Mode::Sliced), Err(Error::Busy));
    let b = host.open(SessionId(9), Mode::Sliced).unwrap();
    let first = host.lane(a).unwrap().submit(input(1)).unwrap();
    let next = host.lane(cron).unwrap().submit(input(2)).unwrap();
    let live = grant(host.lane(a).unwrap());
    let other = host.lane(b).unwrap();
    other.submit(input(1)).unwrap();
    let independent = grant(other);
    assert_ne!(independent.task(), first);
    assert_ne!(independent.run(), live.run());
    assert_eq!(other.request_stop(first), Err(Error::Stale));
    let lane = host.lane(cron).unwrap();
    assert_eq!(lane.check_current(independent), Err(Error::Stale));
    assert_eq!(lane.park(live, &[1]), Err(Error::WrongPhase));
    assert_eq!(lane.amend(first, 0), Err(Error::WrongPhase));
    assert_eq!(lane.grant(), Err(Error::Busy));
    assert_eq!(lane.committed(first), Err(Error::WrongPhase));
    lane.finish(live, Outcome::Completed).unwrap();
    assert_eq!(lane.phase(first), Ok(Phase::Committing(Outcome::Completed)));
    assert_eq!(lane.finish(live, Outcome::Failed), Err(Error::WrongPhase));
    assert_eq!(lane.request_stop(first), Ok(false));
    assert_eq!(lane.grant(), Err(Error::Busy));
    assert_eq!(lane.committed(first), Ok(Outcome::Completed));
    assert_eq!(grant(lane).task(), next);
    assert_eq!(lane.committed(first), Err(Error::Stale));
    assert_eq!(lane.grant(), Err(Error::Busy));
}

#[test]
fn corrected_model_result_cannot_park_finish_or_release_a_new_slice() {
    let mut host = Coordinator::new(42, 1, 4);
    let id = host.open(SessionId(1), Mode::Sliced).unwrap();
    let lane = host.lane(id).unwrap();
    let job = lane.submit(input(1)).unwrap();
    let old = grant(lane);
    assert_eq!(lane.discard(old), Err(Error::WrongPhase));
    assert_eq!(lane.amend(job, 0), Ok(1));
    assert_eq!(lane.amend(job, 0), Err(Error::Stale));
    assert_eq!(lane.check_current(old), Err(Error::Stale));
    assert_eq!(lane.park(old, &[1]), Err(Error::Stale));
    assert_eq!(lane.finish(old, Outcome::Completed), Err(Error::Stale));
    assert_eq!(lane.grant(), Err(Error::Busy));
    lane.discard(old).unwrap();
    let new = grant(lane);
    assert_eq!(new.run(), old.run());
    assert_eq!(new.revision(), 1);
    assert_eq!(lane.discard(old), Err(Error::Stale));
    assert_eq!(lane.check_current(new), Ok(()));
    assert_eq!(lane.request_stop(job), Ok(true));
    assert_eq!(lane.request_stop(job), Ok(false));
    assert_eq!(lane.finish(new, Outcome::Completed), Err(Error::Stale));
    assert_eq!(lane.grant(), Err(Error::Busy));
    lane.discard(new).unwrap();
    assert_eq!(lane.grant(), Err(Error::Busy));
    assert_eq!(lane.committed(job), Ok(Outcome::Stopped(Stop::Requested)));
}

#[test]
fn all_three_call_orders_resume_once_preserving_actor_requests_and_budget() {
    for order in [
        [1, 2, 3],
        [1, 3, 2],
        [2, 1, 3],
        [2, 3, 1],
        [3, 1, 2],
        [3, 2, 1],
    ] {
        let mut host = Coordinator::new(1, 1, 3);
        let id = host.open(SessionId(7), Mode::Sliced).unwrap();
        let lane = host.lane(id).unwrap();
        let a = lane
            .submit(Input {
                requests: vec![RequestId(11), RequestId(12)],
                ..input(1)
            })
            .unwrap();
        let old = grant(lane);
        assert_eq!(lane.park(old, &[1, 1]), Err(Error::BadInput));
        assert_eq!(lane.park(old, &[]), Err(Error::BadInput));
        let batch = lane.park(old, &[1, 2, 3]).unwrap();
        let b = lane.submit(input(2)).unwrap();
        let other = grant(lane);
        assert_eq!(other.task(), b);
        assert_eq!(lane.receipt(batch, 0), Err(Error::Stale));
        for &call in &order[..2] {
            assert_eq!(lane.receipt(batch, call), Ok(Receipt::Pending));
            assert_eq!(lane.receipt(batch, call), Err(Error::Stale));
        }
        lane.finish(other, Outcome::Failed).unwrap();
        assert_eq!(lane.committed(b), Ok(Outcome::Failed));
        assert_eq!(lane.grant(), Ok(None));
        assert_eq!(lane.receipt(batch, order[2]), Ok(Receipt::Ready));
        let resumed = grant(lane);
        assert_eq!(resumed.task(), a);
        assert_ne!(old, resumed);
        assert_eq!(old.run(), resumed.run());
        let context = lane.input(a).unwrap();
        assert_eq!(context.owner, OwnerId(1));
        assert_eq!(context.requests, [RequestId(11), RequestId(12)]);
        assert_eq!(context.deadline, 100);
        let later = lane.park(resumed, &[1]).unwrap();
        assert_eq!(lane.receipt(batch, 1), Err(Error::Stale));
        assert_eq!(lane.grant(), Ok(None));
        lane.amend(a, 0).unwrap();
        assert_eq!(lane.receipt(later, 1), Ok(Receipt::Replan));
        assert_eq!(lane.receipt(later, 1), Err(Error::Stale));
        let last = grant(lane);
        assert_eq!(last.revision(), 1);
        lane.finish(last, Outcome::Completed).unwrap();
        lane.committed(a).unwrap();
        assert_eq!(lane.grant(), Ok(None));
        host.close(id).unwrap();
    }
}

#[test]
fn absolute_deadline_covers_queue_model_and_parked_work_without_stealing_the_holder() {
    let mut host = Coordinator::new(4, 1, 4);
    let id = host.open(SessionId(7), Mode::Sliced).unwrap();
    let lane = host.lane(id).unwrap();
    let waiting = lane.submit(input(1)).unwrap();
    let deciding = lane.submit(input(2)).unwrap();
    let queued = lane.submit(input(3)).unwrap();
    let first = grant(lane);
    let batch = lane.park(first, &[10, 20]).unwrap();
    let live = grant(lane);
    host.advance_to(99).unwrap();
    assert_eq!(host.lane(id).unwrap().check_current(live), Ok(()));
    host.advance_to(100).unwrap();
    assert_eq!(host.advance_to(99), Err(Error::ClockReversed));
    let lane = host.lane(id).unwrap();
    assert_eq!(lane.submit(input(4)), Err(Error::Expired));
    assert_eq!(lane.committed(queued), Ok(Outcome::Stopped(Stop::Expired)));
    assert_eq!(lane.phase(waiting), Ok(Phase::Waiting));
    assert_eq!(lane.stop_reason(waiting), Ok(Some(Stop::Expired)));
    assert_eq!(lane.receipt(batch, 20), Ok(Receipt::Pending));
    assert_eq!(lane.receipt(batch, 10), Ok(Receipt::Stopped));
    assert_eq!(lane.committed(waiting), Ok(Outcome::Stopped(Stop::Expired)));
    assert_eq!(lane.grant(), Err(Error::Busy));
    assert_eq!(lane.check_current(live), Err(Error::Stale));
    lane.discard(live).unwrap();
    assert_eq!(
        lane.committed(deciding),
        Ok(Outcome::Stopped(Stop::Expired))
    );
    assert_eq!(lane.grant(), Ok(None));
}

#[test]
fn invalidation_and_host_restart_fence_identical_local_sequences() {
    let mut old_host = Coordinator::new(44, 1, 1);
    let old_id = old_host.open(SessionId(1), Mode::Sliced).unwrap();
    let lane = old_host.lane(old_id).unwrap();
    let task = lane.submit(input(1)).unwrap();
    let old = grant(lane);
    let batch = lane.park(old, &[77]).unwrap();
    lane.invalidate();
    assert_eq!(lane.submit(input(2)), Err(Error::Draining));
    assert_eq!(old_host.close(old_id), Err(Error::Busy));
    let lane = old_host.lane(old_id).unwrap();
    assert_eq!(lane.receipt(batch, 77), Ok(Receipt::Stopped));
    assert_eq!(
        lane.committed(task),
        Ok(Outcome::Stopped(Stop::Invalidated))
    );
    old_host.close(old_id).unwrap();
    let mut new_host = Coordinator::new(45, 1, 1);
    for host in [&mut old_host, &mut new_host] {
        let new_id = host.open(SessionId(1), Mode::Sliced).unwrap();
        assert_ne!(old_id, new_id);
        assert!(matches!(host.lane(old_id), Err(Error::Stale)));
        assert_eq!(host.close(old_id), Err(Error::Stale));
        let lane = host.lane(new_id).unwrap();
        let fresh = lane.submit(input(1)).unwrap();
        let current = grant(lane);
        assert_eq!(lane.request_stop(task), Err(Error::Stale));
        assert_eq!(lane.finish(old, Outcome::Completed), Err(Error::Stale));
        let active = lane.park(current, &[77]).unwrap();
        assert_eq!(lane.receipt(batch, 77), Err(Error::Stale));
        assert_eq!(lane.phase(fresh), Ok(Phase::Waiting));
        assert_eq!(lane.receipt(active, 77), Ok(Receipt::Ready));
    }
}

#[test]
fn capacity_duplicate_members_and_shutdown_do_not_silently_free_work() {
    let mut host = Coordinator::new(42, 1, 2);
    let id = host.open(SessionId(1), Mode::Sliced).unwrap();
    assert_eq!(host.open(SessionId(2), Mode::Sliced), Err(Error::Capacity));
    let lane = host.lane(id).unwrap();
    assert_eq!(
        lane.submit(Input {
            requests: vec![],
            ..input(0)
        }),
        Err(Error::BadInput)
    );
    assert_eq!(
        lane.submit(Input {
            requests: vec![RequestId(1); 2],
            ..input(0)
        }),
        Err(Error::DuplicateInput)
    );
    let first = lane.submit(input(1)).unwrap();
    assert_eq!(
        lane.submit(Input {
            requests: vec![RequestId(2), RequestId(1)],
            ..input(0)
        }),
        Err(Error::DuplicateInput)
    );
    let second = lane.submit(input(2)).unwrap();
    assert_eq!(lane.submit(input(3)), Err(Error::Capacity));
    let live = grant(lane);
    lane.request_stop(first).unwrap();
    host.shutdown();
    host.shutdown();
    assert_eq!(host.open(SessionId(2), Mode::Sliced), Err(Error::Draining));
    let lane = host.lane(id).unwrap();
    assert_eq!(lane.committed(second), Ok(Outcome::Stopped(Stop::Shutdown)));
    assert_eq!(lane.submit(input(3)), Err(Error::Draining));
    lane.discard(live).unwrap();
    assert_eq!(lane.committed(first), Ok(Outcome::Stopped(Stop::Requested)));
    host.close(id).unwrap();
}
