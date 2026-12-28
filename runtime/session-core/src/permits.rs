//! One-shot authorization at the trusted handler boundary. This ledger owns
//! invocation slots, not the runner's process, memory or scheduling budgets.

use std::collections::HashMap;
use std::sync::Arc;

#[derive(Default)]
pub struct Scope {
    pub allow: Option<Vec<String>>,
    pub deny: Vec<String>,
}

impl Scope {
    fn allows(&self, tool: &str) -> bool {
        self.allow
            .as_ref()
            .is_none_or(|names| names.iter().any(|n| n == tool))
            && !self.deny.iter().any(|n| n == tool)
    }
}

/// The trusted adapter resolves the actor independently of model arguments.
/// Digests bind routing/work identity and the exact arguments, not their logs.
#[derive(Clone, PartialEq, Eq)]
pub struct Operation {
    pub actor: Option<String>,
    pub requires_identity: bool,
    pub tool: String,
    pub target: [u8; 32],
    pub arguments: [u8; 32],
    pub revision: u64,
    pub plugin: String,
    pub generation: u64,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Denied {
    Invalid,
    Unauthorized,
    Capacity,
    Stale,
}

/// Only a lookup key. Possessing one without a matching live record does not
/// grant authority. Keeping the issuer alive prevents address reuse across pools.
pub struct Handle {
    issuer: Arc<()>,
    epoch: u64,
}

impl Handle {
    pub fn epoch(&self) -> u64 {
        self.epoch
    }
}

// Removing the entry consumes its only lease, even at the dynamic FFI boundary.
struct Lease {
    generation: u64,
}

enum Slot {
    Granted(Operation),
    Running(Lease),
    Isolated { generation: u64 },
}

pub struct PermitPool {
    issuer: Arc<()>,
    next: u64,
    limit: usize,
    slots: HashMap<u64, Slot>,
}

impl PermitPool {
    pub fn new(limit: usize) -> Result<Self, Denied> {
        if limit == 0 {
            return Err(Denied::Invalid);
        }
        Ok(Self {
            issuer: Arc::new(()),
            next: 0,
            limit,
            slots: HashMap::new(),
        })
    }

    /// (available, granted or running, isolated). No separate release counter.
    pub fn snapshot(&self) -> (usize, usize, usize) {
        let isolated = self
            .slots
            .values()
            .filter(|s| matches!(s, Slot::Isolated { .. }))
            .count();
        (
            self.limit - self.slots.len(),
            self.slots.len() - isolated,
            isolated,
        )
    }

    pub fn issue(&mut self, op: Operation, parent: &Scope) -> Result<Handle, Denied> {
        let invalid = |s: &str| s.trim().is_empty() || s.len() > 1024 || s.contains('\0');
        if invalid(&op.tool)
            || invalid(&op.plugin)
            || op.generation == 0
            || op.actor.as_deref().is_some_and(invalid)
        {
            return Err(Denied::Invalid);
        }
        if (op.requires_identity && op.actor.is_none()) || !parent.allows(&op.tool) {
            return Err(Denied::Unauthorized);
        }
        if self.slots.len() >= self.limit {
            return Err(Denied::Capacity);
        }
        self.next = self.next.checked_add(1).ok_or(Denied::Capacity)?;
        self.slots.insert(self.next, Slot::Granted(op));
        Ok(Handle {
            issuer: self.issuer.clone(),
            epoch: self.next,
        })
    }

    fn slot(&mut self, handle: &Handle) -> Result<&mut Slot, Denied> {
        if !Arc::ptr_eq(&self.issuer, &handle.issuer) {
            return Err(Denied::Stale);
        }
        self.slots.get_mut(&handle.epoch()).ok_or(Denied::Stale)
    }

    pub fn revoke(&mut self, handle: &Handle) -> Result<(), Denied> {
        if !matches!(self.slot(handle)?, Slot::Granted(_)) {
            return Err(Denied::Stale);
        }
        self.slots.remove(&handle.epoch());
        Ok(())
    }

    /// Fail closed: even a rejected consumption burns the unstarted grant.
    pub fn consume(
        &mut self,
        handle: &Handle,
        now: &Operation,
        current: &Scope,
    ) -> Result<(), Denied> {
        let slot = self.slot(handle)?;
        let Slot::Granted(op) = slot else {
            return Err(Denied::Stale);
        };
        if op != now || !current.allows(&now.tool) {
            self.slots.remove(&handle.epoch());
            return Err(Denied::Unauthorized);
        }
        *slot = Slot::Running(Lease {
            generation: now.generation,
        });
        Ok(())
    }

    pub fn release(&mut self, handle: &Handle) -> Result<(), Denied> {
        if !matches!(self.slot(handle)?, Slot::Running(_)) {
            return Err(Denied::Stale);
        }
        self.slots.remove(&handle.epoch());
        Ok(())
    }

    pub fn quarantine(&mut self, handle: &Handle) -> Result<(), Denied> {
        let slot = self.slot(handle)?;
        let Slot::Running(lease) = slot else {
            return Err(Denied::Stale);
        };
        *slot = Slot::Isolated {
            generation: lease.generation,
        };
        Ok(())
    }

    /// A cleanup receipt must identify both the invocation and its owner.
    pub fn confirm(&mut self, handle: &Handle, epoch: u64, generation: u64) -> Result<(), Denied> {
        if epoch != handle.epoch()
            || !matches!(self.slot(handle)?, Slot::Isolated { generation: g } if *g == generation)
        {
            return Err(Denied::Stale);
        }
        self.slots.remove(&epoch);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn operation(tool: &str) -> Operation {
        Operation {
            actor: Some("user".into()),
            requires_identity: true,
            tool: tool.into(),
            target: [1; 32],
            arguments: [2; 32],
            revision: 0,
            plugin: "plugin".into(),
            generation: 1,
        }
    }

    #[test]
    fn a1_all_5184_pairs() {
        let tools = ["read", "send", "exec"];
        let names = |mask: usize| {
            tools
                .iter()
                .enumerate()
                .filter(|(i, _)| mask & (1 << i) != 0)
                .map(|(_, t)| t.to_string())
                .collect()
        };
        let scope = |index: usize| Scope {
            allow: (index < 64).then(|| names(index / 8)),
            deny: names(index % 8),
        };
        let mut pool = PermitPool::new(1).unwrap();
        for a in 0..72 {
            for b in 0..72 {
                for (i, name) in tools.iter().enumerate() {
                    let visible =
                        |s: usize| (s >= 64 || (s / 8) & (1 << i) != 0) && s & (1 << i) == 0;
                    let op = operation(name);
                    let accepted = pool.issue(op.clone(), &scope(a)).and_then(|h| {
                        pool.consume(&h, &op, &scope(b))?;
                        pool.release(&h)
                    });
                    assert_eq!(accepted.is_ok(), visible(a) && visible(b), "{a} {b} {name}");
                    assert_eq!(pool.snapshot(), (1, 0, 0));
                }
            }
        }
    }

    #[test]
    fn a1_rejects_changed_facts_and_burns_grant() {
        let mut pool = PermitPool::new(1).unwrap();
        let scope = Scope::default();
        let op = operation("read");
        assert!(
            pool.issue(
                Operation {
                    actor: None,
                    ..op.clone()
                },
                &scope
            )
            .is_err()
        );
        for changed in [
            Operation {
                actor: Some("other".into()),
                ..op.clone()
            },
            Operation {
                requires_identity: false,
                ..op.clone()
            },
            Operation {
                tool: "exec".into(),
                ..op.clone()
            },
            Operation {
                target: [3; 32],
                ..op.clone()
            },
            Operation {
                arguments: [3; 32],
                ..op.clone()
            },
            Operation {
                revision: 1,
                ..op.clone()
            },
            Operation {
                plugin: "other".into(),
                ..op.clone()
            },
            Operation {
                generation: 2,
                ..op.clone()
            },
        ] {
            let h = pool.issue(op.clone(), &scope).unwrap();
            assert_eq!(
                pool.consume(&h, &changed, &scope),
                Err(Denied::Unauthorized)
            );
            assert_eq!(pool.consume(&h, &op, &scope), Err(Denied::Stale));
        }
    }

    #[test]
    fn r1_no_double_return_or_cross_pool_cleanup() {
        let mut pool = PermitPool::new(2).unwrap();
        let mut other = PermitPool::new(1).unwrap();
        let op = operation("exec");
        let scope = Scope::default();
        let a = pool.issue(op.clone(), &scope).unwrap();
        let b = pool.issue(op.clone(), &scope).unwrap();
        let foreign = other.issue(op.clone(), &scope).unwrap();
        assert!(pool.revoke(&foreign).is_err());
        assert!(pool.release(&a).is_err());
        pool.consume(&a, &op, &scope).unwrap();
        assert!(pool.consume(&a, &op, &scope).is_err());
        assert!(pool.revoke(&a).is_err());
        pool.quarantine(&a).unwrap();
        assert!(pool.quarantine(&a).is_err());
        assert!(pool.release(&a).is_err());
        assert!(pool.confirm(&a, b.epoch(), 1).is_err());
        assert!(pool.confirm(&a, a.epoch(), 2).is_err());
        assert_eq!(pool.snapshot(), (0, 1, 1));
        assert!(pool.issue(op.clone(), &scope).is_err());
        pool.revoke(&b).unwrap();
        assert!(pool.revoke(&b).is_err());
        assert!(pool.consume(&b, &op, &scope).is_err());
        let c = pool.issue(op.clone(), &scope).unwrap();
        pool.consume(&c, &op, &scope).unwrap();
        pool.confirm(&a, a.epoch(), 1).unwrap();
        assert!(pool.confirm(&a, a.epoch(), 1).is_err());
        assert_eq!(pool.snapshot(), (1, 1, 0));
        pool.release(&c).unwrap();
        assert!(pool.release(&c).is_err());
        assert_eq!(pool.snapshot(), (2, 0, 0));
    }
}
