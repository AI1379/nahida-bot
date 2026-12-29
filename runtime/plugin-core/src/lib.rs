//! The application-owned plugin directory. Every mutation is a synchronous
//! transition. No Python objects, I/O, callbacks or async runtime live here.
#![forbid(unsafe_code)]

mod batch;
#[cfg(test)]
mod tests;

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use batch::{Batch, Handler, Kind};
pub use batch::{Declaration, MAX_BATCH};

const MAX_OWNERS: usize = 1024;
const MAX_ENTRIES: usize = 32768;
const MAX_CALLS: usize = 8192;
pub const MAX_CAPABILITIES: usize = 512;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    Invalid,
    Conflict,
    Version,
    Stale,
    Forbidden,
    Draining,
    Capacity,
    Exhausted,
}

impl Error {
    pub fn message(self) -> &'static str {
        match self {
            Self::Invalid => "invalid plugin declaration or argument",
            Self::Conflict => "plugin owner or entry conflict",
            Self::Version => "plugin catalog version conflict",
            Self::Stale => "stale plugin lease, handler or call",
            Self::Forbidden => "plugin capability or context denied",
            Self::Draining => "previous plugin handler still draining",
            Self::Capacity => "plugin catalog capacity reached",
            Self::Exhausted => "plugin sequence exhausted",
        }
    }
}

fn valid(value: &str, limit: usize) -> bool {
    !value.is_empty()
        && value.len() <= limit
        && value.trim() == value
        && !value.chars().any(char::is_control)
}

/// An opaque, unforgeable identity. Even when all counters and names match
/// after restart, a retained handle cannot reference the new allocation.
#[derive(Debug)]
pub struct Lease(Arc<Identity>);

#[derive(Debug)]
struct Identity {
    owner: Arc<str>,
    version: String,
    generation: u64,
}

impl Lease {
    pub fn generation(&self) -> u64 {
        self.0.generation
    }

    pub fn owner(&self) -> &str {
        &self.0.owner
    }

    pub fn version(&self) -> &str {
        &self.0.version
    }
}

struct Package {
    identity: Arc<Identity>,
    capabilities: HashSet<String>,
    // Monotonic IDs let us detect all retired references with one number,
    // including after a publication removes every entry in a package.
    high_ref: u64,
    handlers: HashMap<u64, Arc<Handler>>,
}

impl Package {
    fn authorize(&self, capability: &str) -> Result<(), Error> {
        if !valid(capability, 256) {
            return Err(Error::Invalid);
        }
        if !self.capabilities.contains(capability) {
            return Err(Error::Forbidden);
        }
        Ok(())
    }
}

struct Route {
    identity: Arc<Identity>,
    handler_ref: u64,
    // Preserve registration order for callers that enumerate a kind.
    order: (u64, usize),
}

/// No caller-provided IDs can manufacture a call or choose the next actor.
#[derive(Debug)]
pub struct Call {
    identity: Arc<Identity>,
    id: u64,
}

struct Invocation {
    identity: Arc<Identity>,
    handler_ref: u64,
    handler: Arc<Handler>,
    actor: String,
    revision: u64,
    cancelled: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Snapshot {
    pub version: u64,
    pub active: usize,
    pub preparing: usize,
    pub entries: usize,
    pub calls: usize,
}

/// Host startup creates one catalog, shared by all supported entry points.
#[derive(Default)]
pub struct Catalog {
    version: u64,
    generation: u64,
    last_call: u64,
    preparing: HashMap<Arc<str>, Package>,
    active: HashMap<Arc<str>, Package>,
    routes: HashMap<Kind, HashMap<Arc<str>, Route>>,
    // The Python callback table uses references across all owners.
    ref_owners: HashMap<u64, u64>,
    calls: HashMap<u64, Invocation>,
}

impl Catalog {
    pub fn version(&self) -> u64 {
        self.version
    }

    pub fn snapshot(&self) -> Snapshot {
        Snapshot {
            version: self.version,
            active: self.active.len(),
            preparing: self.preparing.len(),
            entries: self.routes.values().map(HashMap::len).sum(),
            calls: self.calls.len(),
        }
    }

    /// Preparation never makes a declaration live. One replacement can be
    /// prepared while the old generation is active or draining.
    pub fn prepare(
        &mut self,
        owner: &str,
        version: &str,
        capabilities: Vec<String>,
    ) -> Result<Lease, Error> {
        if !valid(owner, 256) || !valid(version, 256) {
            return Err(Error::Invalid);
        }
        if capabilities.len() > MAX_CAPABILITIES || self.preparing.len() >= MAX_OWNERS {
            return Err(Error::Capacity);
        }
        if capabilities.iter().any(|c| !valid(c, 256)) {
            return Err(Error::Invalid);
        }
        if self.preparing.contains_key(owner) {
            return Err(Error::Conflict);
        }
        self.generation = self.generation.checked_add(1).ok_or(Error::Exhausted)?;
        let identity = Arc::new(Identity {
            owner: owner.into(),
            version: version.into(),
            generation: self.generation,
        });
        self.preparing.insert(
            identity.owner.clone(),
            Package {
                identity: identity.clone(),
                capabilities: capabilities.into_iter().collect(),
                high_ref: 0,
                handlers: HashMap::new(),
            },
        );
        Ok(Lease(identity))
    }

    fn staged(&self, lease: &Lease) -> Option<&Package> {
        self.preparing
            .get(lease.owner())
            .filter(|p| Arc::ptr_eq(&p.identity, &lease.0))
    }

    fn live(&self, identity: &Arc<Identity>) -> Option<&Package> {
        self.active
            .get(&identity.owner)
            .filter(|p| Arc::ptr_eq(&p.identity, identity))
    }

    pub fn active(&self, lease: &Lease) -> bool {
        self.live(&lease.0).is_some()
    }

    /// Check a staged generation while the incumbent still serves requests.
    /// Publish repeats the checks after the incumbent has drained.
    pub fn validate_replacement(
        &self,
        lease: &Lease,
        entries: Vec<Declaration>,
    ) -> Result<(), Error> {
        self.staged(lease).ok_or(Error::Stale)?;
        let previous = self.active.get(lease.owner()).ok_or(Error::Stale)?;
        let batch = Batch::validate(entries, None)?;
        self.validate_routes(lease, Some(previous), &batch)
    }

    /// Validate a full owner snapshot before touching the routing table.
    /// Rejected updates leave existing handlers and their calls untouched.
    pub fn publish(
        &mut self,
        lease: &Lease,
        expected_version: u64,
        entries: Vec<Declaration>,
    ) -> Result<u64, Error> {
        let current = self.live(&lease.0);
        if current.is_none() {
            self.staged(lease).ok_or(Error::Stale)?;
            if self.active.contains_key(lease.owner()) {
                return Err(Error::Conflict);
            }
            if self.active.len() >= MAX_OWNERS {
                return Err(Error::Capacity);
            }
        }
        if expected_version != self.version {
            return Err(Error::Version);
        }
        let next = self.version.checked_add(1).ok_or(Error::Exhausted)?;
        // Keep one version increment in reserve per active lease. Revocation
        // must remain available even after publish exhausts the counter.
        next.checked_add((self.active.len() + usize::from(current.is_none())) as u64)
            .ok_or(Error::Exhausted)?;
        let batch = Batch::validate(entries, current)?;
        self.validate_routes(lease, current, &batch)?;

        // All fallible checks are complete. There is no callback or suspension
        // point between losing the old routes and publishing the replacement.
        if current.is_none() {
            let package = self
                .preparing
                .remove(lease.owner())
                .expect("validated preparation");
            self.active.insert(lease.0.owner.clone(), package);
        }
        let package = self.active.get_mut(lease.owner()).expect("validated owner");
        for (id, handler) in &package.handlers {
            if !batch.handlers.contains_key(id) {
                handler.unroute(&mut self.routes);
                self.ref_owners.remove(id);
            }
        }
        for id in batch.handlers.keys() {
            self.ref_owners.insert(*id, lease.generation());
        }
        package.handlers = batch.handlers;
        package.high_ref = batch.high_ref;
        for (index, (kind, name, id)) in batch.routes.into_iter().enumerate() {
            self.routes
                .entry(kind)
                .or_default()
                .entry(name)
                .or_insert_with(|| Route {
                    identity: lease.0.clone(),
                    handler_ref: id,
                    order: (next, index),
                });
        }
        self.version = next;
        Ok(next)
    }

    fn validate_routes(
        &self,
        lease: &Lease,
        current: Option<&Package>,
        batch: &Batch,
    ) -> Result<(), Error> {
        let replacing = current.is_some_and(|p| !Arc::ptr_eq(&p.identity, &lease.0));
        let old_count = current.map_or(0, |p| p.handlers.values().map(|h| h.names.len()).sum());
        let mut occupied = self.snapshot().entries - old_count + batch.routes.len();
        if batch.handlers.keys().any(|id| {
            self.ref_owners
                .get(id)
                .is_some_and(|g| *g != lease.generation())
        }) {
            return Err(Error::Conflict);
        }
        for (kind, name, _) in &batch.routes {
            if let Some(route) = self.routes.get(kind).and_then(|routes| routes.get(name))
                && !Arc::ptr_eq(&route.identity, &lease.0)
                && !(replacing && route.identity.owner == lease.0.owner)
            {
                return Err(Error::Conflict);
            }
        }
        // Revocation makes a callback unreachable immediately. Keep its slot
        // and names reserved until the last outstanding execution exits.
        let mut seen = HashSet::new();
        for call in self.calls.values() {
            let mine = Arc::ptr_eq(&lease.0, &call.identity);
            if !mine && call.identity.owner == lease.0.owner {
                if replacing {
                    continue; // Preflight only. Actual publication requires a full drain.
                }
                return Err(Error::Draining);
            }
            if !seen.insert((call.identity.generation, call.handler_ref)) {
                continue;
            }
            let retained = if mine {
                batch.handlers.contains_key(&call.handler_ref)
            } else {
                self.live(&call.identity)
                    .is_some_and(|p| p.handlers.contains_key(&call.handler_ref))
            };
            if !retained {
                if call.handler.overlaps(batch) || batch.handlers.contains_key(&call.handler_ref) {
                    return Err(Error::Draining);
                }
                occupied += call.handler.names.len();
            }
        }
        if occupied > MAX_ENTRIES {
            return Err(Error::Capacity);
        }
        Ok(())
    }

    pub fn lookup(&self, kind: &str, name: &str) -> Result<Option<(String, u64, u64)>, Error> {
        let kind = batch::kind(kind)?;
        if !valid(name, 1024) {
            return Err(Error::Invalid);
        }
        Ok(self
            .routes
            .get(kind)
            .and_then(|routes| routes.get(name))
            .map(|r| {
                (
                    r.identity.owner.to_string(),
                    r.identity.generation,
                    r.handler_ref,
                )
            }))
    }

    pub fn entries(&self, kind: &str) -> Result<Vec<(String, String, u64, u64)>, Error> {
        let Some(routes) = self.routes.get(batch::kind(kind)?) else {
            return Ok(Vec::new());
        };
        let mut ordered = routes.iter().collect::<Vec<_>>();
        ordered.sort_unstable_by_key(|(_, route)| route.order);
        Ok(ordered
            .into_iter()
            .map(|(name, r)| {
                (
                    name.to_string(),
                    r.identity.owner.to_string(),
                    r.identity.generation,
                    r.handler_ref,
                )
            })
            .collect())
    }

    pub fn revoke(&mut self, lease: &Lease) -> bool {
        if self.staged(lease).is_some() {
            self.preparing.remove(lease.owner());
            return true;
        }
        if !self.active(lease) {
            return false;
        }
        let package = self.active.remove(lease.owner()).expect("validated owner");
        for (id, handler) in &package.handlers {
            handler.unroute(&mut self.routes);
            self.ref_owners.remove(id);
        }
        self.version += 1; // guaranteed by publish's reserved version budget
        true
    }

    /// The trusted host limits which SDK methods it offers during preparation.
    /// The same immutable capability ceiling applies in both phases.
    pub fn check_preparing(&self, lease: &Lease, capability: &str) -> Result<(), Error> {
        self.staged(lease)
            .ok_or(Error::Stale)?
            .authorize(capability)
    }

    pub fn open_call(
        &mut self,
        lease: &Lease,
        handler_ref: u64,
        actor: &str,
        revision: u64,
    ) -> Result<Call, Error> {
        let handler = self
            .live(&lease.0)
            .ok_or(Error::Stale)?
            .handlers
            .get(&handler_ref)
            .ok_or(Error::Stale)?
            .clone();
        if !actor.is_empty() && !valid(actor, 1024) {
            return Err(Error::Invalid);
        }
        if self.calls.len() >= MAX_CALLS {
            return Err(Error::Capacity);
        }
        self.last_call = self.last_call.checked_add(1).ok_or(Error::Exhausted)?;
        self.calls.insert(
            self.last_call,
            Invocation {
                identity: lease.0.clone(),
                handler_ref,
                handler,
                actor: actor.into(),
                revision,
                cancelled: false,
            },
        );
        Ok(Call {
            identity: lease.0.clone(),
            id: self.last_call,
        })
    }

    fn invocation(&self, call: &Call) -> Result<&Invocation, Error> {
        let invocation = self
            .calls
            .get(&call.id)
            .filter(|c| !c.cancelled && Arc::ptr_eq(&c.identity, &call.identity))
            .ok_or(Error::Stale)?;
        let package = self.live(&call.identity).ok_or(Error::Stale)?;
        if !package.handlers.contains_key(&invocation.handler_ref) {
            return Err(Error::Stale);
        }
        Ok(invocation)
    }

    pub fn check_call(&self, call: &Call) -> Result<(), Error> {
        self.invocation(call).map(|_| ())
    }

    pub fn check_context(&self, call: &Call, actor: &str, revision: u64) -> Result<(), Error> {
        let expected = self.invocation(call)?;
        if expected.actor != actor || expected.revision != revision {
            return Err(Error::Forbidden);
        }
        Ok(())
    }

    pub fn check(&self, lease: &Lease, capability: &str, call: Option<&Call>) -> Result<(), Error> {
        let package = self.live(&lease.0).ok_or(Error::Stale)?;
        if let Some(call) = call {
            if !Arc::ptr_eq(&lease.0, &call.identity) {
                return Err(Error::Forbidden);
            }
            self.check_call(call)?;
        }
        package.authorize(capability)
    }

    /// Stop authorizing the call before cooperative Python cancellation. A
    /// retained callback still owns the slot until its actual exit.
    pub fn cancel_call(&mut self, call: &Call) -> bool {
        if let Some(record) = self.calls.get_mut(&call.id)
            && Arc::ptr_eq(&record.identity, &call.identity)
            && !record.cancelled
        {
            record.cancelled = true;
            return true;
        }
        false
    }

    /// Always allow exact cleanup, including after revocation or unregistration.
    pub fn close_call(&mut self, call: &Call) -> bool {
        if self
            .calls
            .get(&call.id)
            .is_some_and(|c| Arc::ptr_eq(&c.identity, &call.identity))
        {
            self.calls.remove(&call.id);
            true
        } else {
            false
        }
    }
}
