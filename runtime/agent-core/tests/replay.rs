use nahida_agent_core::{
    Action, BackgroundQueue, ClaimPlan, Compaction, Run, Terminal, child_status,
};

fn batch(ids: &[String], safe: Vec<bool>) -> Run {
    let mut run = Run::new(2, false);
    assert_eq!(run.advance(false), Ok(Action::Model));
    assert_eq!(run.respond(ids.to_vec()), Ok(true));
    assert_eq!(run.advance(false), Ok(Action::Tools));
    run.batch(1).unwrap().plan(ids, safe, 4).unwrap();
    run
}

#[test]
fn all_four_read_permutations_resume_exactly_once() {
    let ids: Vec<_> = (0..4).map(|i| format!("read-{i}")).collect();
    let mut cases = 0;
    for a in 0..4 {
        for b in 0..4 {
            for c in 0..4 {
                if a == b || a == c || b == c {
                    continue;
                }
                let mut run = batch(&ids, vec![true; 4]);
                assert_eq!(run.batch(1).unwrap().segment(false), Ok(Some((0, 4, 4))));
                for index in [a, b, c, 6 - a - b - c] {
                    assert!(run.advance(false).is_err());
                    assert!(run.accept(1, &ids).is_err());
                    assert!(run.batch(1).unwrap().receipt(index, "wrong").is_err());
                    run.batch(1).unwrap().receipt(index, &ids[index]).unwrap();
                    assert!(run.batch(1).unwrap().receipt(index, &ids[index]).is_err());
                }
                assert!(run.accept(2, &ids).is_err());
                assert!(run.accept(1, &ids[1..]).is_err());
                let mut reversed = ids.clone();
                reversed.reverse();
                assert!(run.accept(1, &reversed).is_err());
                run.accept(1, &ids).unwrap();
                assert!(run.accept(1, &ids).is_err());
                assert_eq!(run.advance(false), Ok(Action::Model));
                assert!(run.advance(false).is_err());
                assert_eq!(run.respond(vec![]), Ok(false));
                assert_eq!(run.terminal(), Ok(Terminal::ToolsCompleted));
                assert!(run.interrupt(true).is_err());
                assert!(run.advance(false).is_err());
                cases += 1;
            }
        }
    }
    assert_eq!(cases, 24);
}

#[test]
fn duplicate_ids_reject_the_entire_batch_and_never_replace_an_earlier_receipt() {
    use nahida_agent_core::DUPLICATE_CALL_ID;
    let mut run = Run::new(3, false);
    run.advance(false).unwrap();
    assert_eq!(
        run.respond(vec!["a".into(), "a".into()]),
        Err(DUPLICATE_CALL_ID)
    );
    assert!(run.batch(1).is_err());
    run.interrupt(true).unwrap();
    assert_eq!(run.terminal(), Ok(Terminal::ProviderError));

    let ids = ["a".into(), "b".into()];
    let mut run = batch(&ids, vec![true, true]);
    let active = run.batch(1).unwrap();
    active.segment(false).unwrap();
    active.receipt(1, "b").unwrap();
    active.receipt(0, "a").unwrap();
    run.accept(1, &ids).unwrap();
    run.advance(false).unwrap();
    assert_eq!(
        run.respond(vec!["new".into(), "a".into()]),
        Err(DUPLICATE_CALL_ID)
    );
    assert!(run.batch(2).is_err());
}

#[test]
fn unpublished_ids_can_be_replanned_but_active_receipts_cannot_cross_steps() {
    let mut run = Run::new(3, false);
    let ids = ["a", "write", "b"].map(String::from);
    run.advance(false).unwrap();
    run.respond(ids.to_vec()).unwrap();
    assert!(run.replan(true).is_err());
    run.replan(false).unwrap();
    run.advance(false).unwrap();
    run.respond(ids.to_vec()).unwrap();
    run.advance(false).unwrap();
    assert!(run.replan(false).is_err());
    let active = run.batch(2).unwrap();
    active.plan(&ids, vec![true, false, true], 4).unwrap();
    for (slot, id) in ids.iter().enumerate() {
        let workers = usize::from(slot != 1);
        assert_eq!(active.segment(false), Ok(Some((slot, slot + 1, workers))));
        assert!(active.segment(false).is_err());
        assert!(active.cancelled_receipt(slot, id).is_err());
        active.receipt(slot, id).unwrap();
    }
    run.accept(2, &ids).unwrap();
    run.advance(false).unwrap();
    run.respond(vec!["c".into()]).unwrap();
    run.advance(false).unwrap();
    assert!(run.batch(2).is_err());
    assert!(run.batch(3).unwrap().receipt(0, "c").is_err());
}

#[test]
fn cancelled_batch_retires_the_suffix_without_granting_the_write() {
    for before_first in [false, true] {
        let ids = ["read", "write", "later"].map(String::from);
        let mut run = Run::new(3, false).with_retries(1, 1);
        run.advance(false).unwrap();
        run.respond(ids.to_vec()).unwrap();
        assert_eq!(run.advance(before_first), Ok(Action::Tools));
        let active = run.batch(1).unwrap();
        active.plan(&ids, vec![true, false, true], 2).unwrap();
        if !before_first {
            assert_eq!(active.segment(false), Ok(Some((0, 1, 1))));
            active.receipt(0, "read").unwrap();
        }
        assert_eq!(active.segment(!before_first), Ok(None));
        assert!(active.receipt(1, "write").is_err());
        assert!(active.segment(false).is_err());
        assert!(run.retry_tool(1, 1, 1).is_err());
        for (slot, id) in ids.iter().enumerate().skip(usize::from(!before_first)) {
            assert!(run.accept(1, &ids).is_err());
            run.batch(1).unwrap().cancelled_receipt(slot, id).unwrap();
            assert!(run.batch(1).unwrap().cancelled_receipt(slot, id).is_err());
        }
        run.accept(1, &ids).unwrap();
        assert_eq!(
            run.advance(false),
            Ok(Action::Terminal(Terminal::Cancelled))
        );
        assert!(run.advance(false).is_err());
    }
}

#[test]
fn non_finite_savings_never_accept_a_summary() {
    for value in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        let mut guard = Compaction::default();
        assert!(guard.begin(1, 3, 2));
        assert!(!guard.evaluate(100, 99, 0, 1000, value));
        assert_eq!(guard.stopped(), "invalid_min_savings");
        assert!(!guard.begin(10, 3, 2));
    }
}

#[test]
fn route_handoff_is_free_but_stale_decisions_count_and_stop_wins() {
    for stop in [false, true] {
        let mut run = Run::new(1, true);
        assert_eq!(run.advance(false), Ok(Action::Route));
        run.replan(true).unwrap();
        assert_eq!(run.step(), 0);
        assert_eq!(run.advance(false), Ok(Action::Model));
        assert!(run.replan(true).is_err());
        run.replan(false).unwrap();
        assert_eq!(run.step(), 1);
        let reason = if stop {
            Terminal::Cancelled
        } else {
            Terminal::Exhausted
        };
        assert_eq!(run.advance(stop), Ok(Action::Terminal(reason)));
        assert!(run.respond(vec![]).is_err());
    }
    for error in [false, true] {
        let mut run = Run::new(1, false);
        run.advance(false).unwrap();
        run.interrupt(error).unwrap();
        assert_eq!(run.step(), usize::from(error));
        assert_eq!(
            run.terminal(),
            Ok(if error {
                Terminal::ProviderError
            } else {
                Terminal::Cancelled
            })
        );
    }
}

#[test]
fn retries_are_scoped_to_the_live_decision_and_slot() {
    let mut run = Run::new(2, false).with_retries(2, 1);
    assert!(run.retry_model(1).is_err());
    run.advance(false).unwrap();
    assert_eq!(run.retry_model(1), Ok(true));
    assert!(run.retry_model(1).is_err());
    assert_eq!(run.retry_model(2), Ok(true));
    assert_eq!(run.retry_model(3), Ok(false));
    let ids = ["a", "b"].map(String::from);
    run.respond(ids.to_vec()).unwrap();
    run.advance(false).unwrap();
    run.batch(1)
        .unwrap()
        .plan(&ids, vec![true, true], 2)
        .unwrap();
    run.batch(1).unwrap().segment(false).unwrap();
    for (i, id) in ids.iter().enumerate() {
        assert_eq!(run.retry_tool(1, i, 1), Ok(true));
        assert_eq!(run.retry_tool(1, i, 2), Ok(false));
        run.batch(1).unwrap().receipt(i, id).unwrap();
        assert!(run.retry_tool(1, i, 2).is_err());
    }
    run.accept(1, &ids).unwrap();
    run.advance(false).unwrap();
    assert_eq!(run.retry_model(1), Ok(true));
    assert!(run.retry_tool(1, 0, 1).is_err());
}

#[test]
fn refill_and_savings_guards_persist() {
    for (after, reason) in [
        (100, "no_token_reduction"),
        (96, "still_over_budget"),
        (95, "low_savings"),
        (90, ""),
    ] {
        let mut guard = Compaction::default();
        assert!(guard.begin(1, 3, 2));
        assert_eq!(guard.evaluate(100, after, 10, 85, 0.1), after < 100);
        assert_eq!(guard.stopped(), reason);
        assert!(!guard.begin(3, 3, 2));
        assert_eq!(
            guard.stopped(),
            if reason.is_empty() {
                "rapid_refill"
            } else {
                reason
            }
        );
        assert_eq!(guard.attempts(), 1);
    }
}

#[test]
fn cron_skips_owners_and_delayed_jobs_without_consuming_capacity() {
    let plan = ClaimPlan::new("03".into(), 2, vec!["busy".into(), "cooldown".into()]);
    assert_eq!(plan.scan_limit(), 4);
    let rows = [("busy", "01"), ("a", "01"), ("cooldown", "02"), ("b", "03")];
    assert_eq!(
        plan.select(rows.map(|(id, t)| (id.into(), t.into())).to_vec()),
        vec![1, 3]
    );
    let future = ClaimPlan::new("03".into(), 2, Vec::new());
    assert!(
        future
            .select(vec![("later".into(), "04".into())])
            .is_empty()
    );
}

#[test]
fn background_slot_reclaimed_before_and_after_promotion() {
    let mut queue = BackgroundQueue::new(1).unwrap();
    assert!(queue.submit("a".into()).unwrap());
    for id in ["b", "c", "d"] {
        assert!(!queue.submit(id.into()).unwrap());
        assert!(queue.submit(id.into()).is_err());
    }
    assert_eq!(queue.release("b"), Ok(None));
    assert_eq!(queue.release("a"), Ok(Some("c".into())));
    assert_eq!(queue.release("c"), Ok(Some("d".into())));
    assert!(queue.release("a").is_err());
    assert_eq!(queue.release("d"), Ok(None));
    assert!(queue.submit("e".into()).unwrap());
    assert_eq!(child_status("completed", true), "succeeded");
    assert_eq!(child_status("completed", false), "failed");
    assert_eq!(child_status("cancelled", true), "cancelled");
    for state in ["", "incomplete", "failed", "unverified"] {
        assert_eq!(child_status(state, true), "failed");
    }
}
