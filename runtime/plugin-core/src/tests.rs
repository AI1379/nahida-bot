use super::*;

fn row(kind: &str, name: &str, id: u64) -> Declaration {
    (kind.into(), name.into(), id, [7; 32])
}

fn prepare(catalog: &mut Catalog, owner: &str) -> Lease {
    catalog
        .prepare(owner, "1.0.0", vec!["read".into(), "list".into()])
        .unwrap()
}

fn active_echo() -> (Catalog, Lease) {
    let mut catalog = Catalog::default();
    let lease = prepare(&mut catalog, "echo-plugin");
    catalog
        .publish(&lease, 0, vec![row("command", "echo", 1)])
        .unwrap();
    (catalog, lease)
}

#[test]
fn preflight_preserves_active_generation_and_checks_alias_capacity() {
    let (mut c, old) = active_echo();
    let pending = prepare(&mut c, old.owner());
    let call = c.open_call(&old, 1, "", 0).unwrap();
    let before = c.snapshot();
    let names = (0..129)
        .map(|i| row("command", &format!("a{i}"), 2))
        .collect();
    assert_eq!(
        c.validate_replacement(&pending, names),
        Err(Error::Capacity)
    );
    let next = vec![row("command", "echo", 2)];
    assert_eq!(c.validate_replacement(&pending, next.clone()), Ok(()));
    assert_eq!(c.snapshot(), before);
    assert_eq!(c.check_call(&call), Ok(()));
    assert!(c.revoke(&old));
    assert_eq!(
        c.publish(&pending, c.version(), next.clone()),
        Err(Error::Draining)
    );
    assert!(c.close_call(&call));
    assert!(c.publish(&pending, c.version(), next).is_ok());
}

#[test]
fn prepare_is_private_bound_and_abortable() {
    let mut c = Catalog::default();
    let a = prepare(&mut c, "echo-plugin");
    assert_eq!(a.generation(), 1);
    assert_eq!((a.owner(), a.version()), ("echo-plugin", "1.0.0"));
    assert_eq!(
        c.snapshot(),
        Snapshot {
            preparing: 1,
            ..Default::default()
        }
    );
    assert_eq!(
        c.prepare("echo-plugin", "2", vec![]).unwrap_err(),
        Error::Conflict
    );
    assert_eq!(c.check_preparing(&a, "list"), Ok(()));
    assert_eq!(c.check_preparing(&a, "write"), Err(Error::Forbidden));
    assert_eq!(c.check(&a, "list", None), Err(Error::Stale));
    assert_eq!(c.open_call(&a, 1, "", 0).unwrap_err(), Error::Stale);
    assert!(c.revoke(&a));
    assert!(!c.revoke(&a));
    assert_eq!(c.check_preparing(&a, "list"), Err(Error::Stale));
    assert_eq!(c.publish(&a, 0, vec![]), Err(Error::Stale));
    let b = prepare(&mut c, "echo-plugin");
    assert!(b.generation() > a.generation());
    assert_eq!(c.publish(&b, 0, vec![]), Ok(1));
    assert_eq!(c.check_preparing(&b, "list"), Err(Error::Stale));
    assert_eq!(c.check(&b, "list", None), Ok(()));
    assert_eq!(c.check(&b, "write", None), Err(Error::Forbidden));
}

#[test]
fn publication_is_atomic_on_alias_conflict_or_version_race() {
    let (mut c, echo) = active_echo();
    let b = prepare(&mut c, "other");
    let conflict = vec![
        row("tool", "ping", 10),
        row("command", "ping", 11),
        row("command", "echo", 11),
    ];
    let before = c.snapshot();
    assert_eq!(c.publish(&b, 1, conflict), Err(Error::Conflict));
    assert_eq!(c.snapshot(), before);
    assert!(c.lookup("tool", "ping").unwrap().is_none());
    assert!(c.lookup("command", "ping").unwrap().is_none());
    assert_eq!(
        c.lookup("command", "echo"),
        Ok(Some(("echo-plugin".into(), 1, 1)))
    );
    let aliases = vec![row("command", "ping", 2), row("command", "p", 2)];
    assert_eq!(c.publish(&b, 1, aliases), Ok(2));
    assert_eq!(c.publish(&echo, 1, vec![]), Err(Error::Version));
    assert_eq!(
        c.entries("command")
            .unwrap()
            .iter()
            .map(|r| r.0.as_str())
            .collect::<Vec<_>>(),
        ["echo", "ping", "p"]
    );
    assert_eq!(c.lookup("command", "p"), c.lookup("command", "ping"));
    assert!(c.revoke(&b));
    assert_eq!(c.entries("command").unwrap().len(), 1);
    assert_eq!(c.version(), 3);
}

#[test]
fn rejected_edits_preserve_old_binding_and_open_calls() {
    let (mut c, owner) = active_echo();
    let original = row("command", "echo", 1);
    let call = c.open_call(&owner, 1, "actor", 9).unwrap();
    let mut mutation = original.clone();
    mutation.3[31] ^= 1;
    for update in [
        vec![mutation],
        vec![original.clone(), row("command", "alias", 1)],
        vec![original.clone(), row("tool", "echo", 1)],
        vec![row("tool", "echo", 1)],
        vec![row("tool", "x", 2), row("tool", "x", 3)],
        vec![row("tool", "x", 2), row("tool", "y", 2)],
    ] {
        assert_eq!(c.publish(&owner, 1, update), Err(Error::Conflict));
        assert_eq!(c.version(), 1);
        assert!(c.lookup("command", "echo").unwrap().is_some());
        assert!(c.check_context(&call, "actor", 9).is_ok());
    }
    c.publish(&owner, 1, vec![original, row("task", "poll", 2)])
        .unwrap();
    assert_eq!(c.check_call(&call), Ok(()));
    assert!(c.close_call(&call));
}

#[test]
fn contexts_and_capabilities_never_cross_actors_or_owners() {
    let (mut c, owner) = active_echo();
    let b = prepare(&mut c, "b");
    assert_eq!(
        c.publish(&b, 1, vec![row("tool", "prompt", 1)]),
        Err(Error::Conflict)
    );
    c.publish(&b, 1, vec![row("tool", "prompt", 2)]).unwrap();
    let alice = c.open_call(&owner, 1, "alice", 1).unwrap();
    let bob = c.open_call(&owner, 1, "bob", 1).unwrap();
    assert_eq!(c.check_context(&alice, "alice", 2), Err(Error::Forbidden));
    assert_eq!(c.check_context(&bob, "alice", 1), Err(Error::Forbidden));
    assert_eq!(c.check(&b, "read", Some(&alice)), Err(Error::Forbidden));
    assert_eq!(c.check(&owner, "read", Some(&alice)), Ok(()));
    assert_eq!(
        c.check(&owner, "write", Some(&alice)),
        Err(Error::Forbidden)
    );
    assert_eq!(c.open_call(&b, 1, "alice", 1).unwrap_err(), Error::Stale);
    assert!(c.cancel_call(&alice));
    assert!(!c.cancel_call(&alice));
    assert_eq!(c.check(&owner, "read", Some(&alice)), Err(Error::Stale));
    assert_eq!(c.check_call(&alice), Err(Error::Stale));
    assert_eq!(c.check_context(&alice, "alice", 1), Err(Error::Stale));
    assert_eq!(c.check_context(&bob, "bob", 1), Ok(()));
    assert_eq!(c.snapshot().calls, 2);
    assert!(c.close_call(&alice));
    assert!(!c.close_call(&alice));
    assert_eq!(c.snapshot().calls, 1);
    assert!(c.close_call(&bob));
}

#[test]
fn identical_local_counters_do_not_confuse_different_hosts() {
    let (mut c, current) = active_echo();
    let (mut other, foreign) = active_echo();
    let old = other.open_call(&foreign, 1, "a", 9).unwrap();
    let call = c.open_call(&current, 1, "a", 9).unwrap();
    assert_eq!(c.publish(&foreign, 1, vec![]), Err(Error::Stale));
    assert!(!c.revoke(&foreign));
    assert!(!c.active(&foreign));
    assert_eq!(c.check_call(&old), Err(Error::Stale));
    assert!(!c.cancel_call(&old));
    assert!(!c.close_call(&old));
    assert_eq!(c.check_context(&call, "a", 9), Ok(()));
    assert!(other.close_call(&old));
    assert!(c.close_call(&call));
}

#[test]
fn in_flight_mcp_removal_invalidates_immediately_and_reserves_until_exit() {
    let mut c = Catalog::default();
    let lease = prepare(&mut c, "mcp");
    let tool = row("tool", "mcp.load", 1);
    c.publish(&lease, 0, vec![tool.clone()]).unwrap();
    let first = c.open_call(&lease, 1, "", 0).unwrap();
    let second = c.open_call(&lease, 1, "", 0).unwrap();
    let replacement = row("tool", "mcp.load", 2);
    assert_eq!(
        c.publish(&lease, 1, vec![replacement.clone()]),
        Err(Error::Draining)
    );
    c.publish(&lease, 1, vec![]).unwrap();
    assert!(c.lookup("tool", "mcp.load").unwrap().is_none());
    assert_eq!(c.check_call(&first), Err(Error::Stale));
    assert_eq!(c.open_call(&lease, 1, "", 0).unwrap_err(), Error::Stale);
    assert!(c.close_call(&first));
    assert_eq!(
        c.publish(&lease, 2, vec![replacement.clone()]),
        Err(Error::Draining)
    );
    let claimant = prepare(&mut c, "other");
    assert_eq!(
        c.publish(&claimant, 2, vec![row("service", "other:test", 1)]),
        Err(Error::Draining)
    );
    assert_eq!(
        c.publish(&claimant, 2, vec![replacement.clone()]),
        Err(Error::Draining)
    );
    c.publish(&claimant, 2, vec![row("service", "other:test", 3)])
        .unwrap();
    assert!(c.close_call(&second));
    assert_eq!(c.publish(&lease, 3, vec![tool]), Err(Error::Stale));
    assert_eq!(c.publish(&lease, 3, vec![replacement]), Ok(4));
}

#[test]
fn prepare_replacement_while_live_publish_only_after_drain() {
    let (mut c, old) = active_echo();
    let pending = prepare(&mut c, old.owner());
    let a = c.open_call(&old, 1, "a", 0).unwrap();
    let b = c.open_call(&old, 1, "b", 0).unwrap();
    let change = vec![row("command", "echo", 2)];
    assert_eq!(c.publish(&pending, 1, change.clone()), Err(Error::Conflict));
    assert!(c.active(&old));
    assert!(c.revoke(&old));
    assert!(!c.active(&old));
    assert_eq!(c.check_call(&b), Err(Error::Stale));
    assert!(c.close_call(&a));
    assert_eq!(c.publish(&pending, 2, vec![]), Err(Error::Draining));
    assert!(c.close_call(&b));
    assert_eq!(c.publish(&pending, 2, change), Ok(3));
    assert!(!c.revoke(&old));
    assert!(c.active(&pending));
    assert_eq!(c.check(&pending, "list", Some(&b)), Err(Error::Forbidden));
    assert_eq!(
        c.snapshot(),
        Snapshot {
            version: 3,
            active: 1,
            preparing: 0,
            entries: 1,
            calls: 0
        }
    );
}

#[test]
fn invalid_batches_are_invisible_and_limits_have_no_half_published_state() {
    let mut c = Catalog::default();
    assert_eq!(c.prepare("", "1", vec![]).unwrap_err(), Error::Invalid);
    assert_eq!(
        c.prepare("host.core", "1", vec!["\0".into()]).unwrap_err(),
        Error::Invalid
    );
    let p = prepare(&mut c, "host.desktop");
    for d in [
        row("tool", "bad\0key", 7),
        row("unsupported", "x", 8),
        row("event", "key", 0),
        row("provider", " ", 5),
    ] {
        assert_eq!(
            c.publish(&p, 0, vec![row("command", "ping", 6), d]),
            Err(Error::Invalid)
        );
    }
    let batch = vec![row("tool", "duplicate", 1); MAX_BATCH + 1];
    assert_eq!(c.publish(&p, 0, batch), Err(Error::Capacity));
    assert_eq!(
        c.snapshot(),
        Snapshot {
            preparing: 1,
            ..Default::default()
        }
    );
}

#[test]
fn exhausted_sequences_never_wrap_or_prevent_revocation() {
    let (mut c, owner) = active_echo();
    c.last_call = u64::MAX;
    assert_eq!(c.open_call(&owner, 1, "", 0).unwrap_err(), Error::Exhausted);
    c.generation = u64::MAX;
    assert_eq!(c.prepare("x", "1", vec![]).unwrap_err(), Error::Exhausted);
    c.version = u64::MAX - 2;
    assert_eq!(c.publish(&owner, c.version(), vec![]), Ok(u64::MAX - 1));
    assert_eq!(
        c.publish(&owner, c.version(), vec![]),
        Err(Error::Exhausted)
    );
    assert!(c.revoke(&owner));
    assert_eq!(c.version(), u64::MAX);
    assert!(c.ref_owners.is_empty());
}

#[test]
fn repeated_mcp_updates_retain_one_live_id_and_no_history() {
    let mut c = Catalog::default();
    let p = prepare(&mut c, "mcp");
    for id in 1..=10_000 {
        c.publish(&p, c.version(), vec![row("tool", "mcp.load", id)])
            .unwrap();
        assert_eq!(c.snapshot().entries, 1);
        assert_eq!(c.ref_owners.len(), 1);
    }
    assert_eq!(
        c.publish(&p, c.version(), vec![row("tool", "mcp.load", 1)]),
        Err(Error::Stale)
    );
    assert!(c.revoke(&p));
    assert_eq!(c.snapshot().entries, 0);
    assert!(c.active.is_empty() && c.ref_owners.is_empty() && c.calls.is_empty());
}

#[test]
fn cancellation_never_releases_capacity_without_close() {
    let (mut c, p) = active_echo();
    let calls: Vec<_> = (0..MAX_CALLS)
        .map(|_| c.open_call(&p, 1, "", 0).unwrap())
        .collect();
    assert!(c.cancel_call(&calls[0]));
    assert_eq!(c.open_call(&p, 1, "", 0).unwrap_err(), Error::Capacity);
    assert!(c.close_call(&calls[0]));
    let new = c.open_call(&p, 1, "", 0).unwrap();
    for old in &calls[1..] {
        assert!(c.close_call(old));
    }
    assert_eq!(c.snapshot().calls, 1);
    assert!(c.close_call(&new));
    assert_eq!(c.snapshot().calls, 0);
}
