//! Candidate validation and lookup keys. A full owner update may keep an
//! immutable callback or introduce a fresh ID, never repurpose an existing ID.
use std::collections::{BTreeSet, HashMap, HashSet};
use std::sync::Arc;

use crate::{Error, Package, Route, valid};

pub const MAX_BATCH: usize = 4096;
const MAX_COMMAND_NAMES: usize = 128;

/// The trusted SDK resolves the plugin identity from its lease and supplies
/// canonical digests of the typed registration metadata (including permissions).
pub type Declaration = (String, String, u64, [u8; 32]);
pub(crate) type Kind = &'static str;

pub(crate) fn kind(input: &str) -> Result<Kind, Error> {
    const KINDS: &[Kind] = &[
        "command",
        "tool",
        "channel",
        "event",
        "service",
        "provider",
        "webhook",
        "page",
        "surface",
        "status",
        "supplement",
        "context",
        "task",
        "facet",
        "lifecycle",
    ];
    KINDS
        .iter()
        .copied()
        .find(|&k| k == input)
        .ok_or(Error::Invalid)
}

#[derive(Eq, PartialEq)]
pub(crate) struct Handler {
    kind: Kind,
    pub names: BTreeSet<Arc<str>>,
    digest: [u8; 32],
}

impl Handler {
    pub fn overlaps(&self, pending: &Batch) -> bool {
        self.names
            .iter()
            .any(|name| pending.keys.contains(&(self.kind, name.clone())))
    }

    pub fn unroute(&self, catalog: &mut HashMap<Kind, HashMap<Arc<str>, Route>>) {
        if let Some(routes) = catalog.get_mut(self.kind) {
            for name in &self.names {
                routes.remove(name);
            }
        }
    }
}

#[derive(Default)]
pub(crate) struct Batch {
    pub high_ref: u64,
    pub handlers: HashMap<u64, Arc<Handler>>,
    pub routes: Vec<(Kind, Arc<str>, u64)>,
    keys: HashSet<(Kind, Arc<str>)>,
}

impl Batch {
    pub fn validate(entries: Vec<Declaration>, previous: Option<&Package>) -> Result<Self, Error> {
        if entries.len() > MAX_BATCH {
            return Err(Error::Capacity);
        }
        let mut batch = Self {
            high_ref: previous.map_or(0, |p| p.high_ref),
            ..Default::default()
        };
        for (category, name, id, digest) in entries {
            let kind = kind(&category)?;
            if id == 0 || !valid(&name, 1024) {
                return Err(Error::Invalid);
            }
            let name = Arc::<str>::from(name);
            if !batch.keys.insert((kind, name.clone())) {
                return Err(Error::Conflict);
            }
            let handler = batch.handlers.entry(id).or_insert_with(|| {
                Arc::new(Handler {
                    kind,
                    names: BTreeSet::new(),
                    digest,
                })
            });
            // Only a command and its aliases may share a callback.
            let handler = Arc::get_mut(handler).expect("unpublished callback is unique");
            if !handler.names.is_empty()
                && (kind != "command" || handler.kind != kind || handler.digest != digest)
            {
                return Err(Error::Conflict);
            }
            if handler.names.len() >= MAX_COMMAND_NAMES {
                return Err(Error::Capacity);
            }
            handler.names.insert(name.clone());
            batch.high_ref = batch.high_ref.max(id);
            batch.routes.push((kind, name, id));
        }

        if let Some(old) = previous {
            for (id, proposed) in &mut batch.handlers {
                if *id <= old.high_ref {
                    let active = old.handlers.get(id).ok_or(Error::Stale)?;
                    if active != proposed {
                        return Err(Error::Conflict);
                    }
                    *proposed = active.clone();
                }
            }
        }
        Ok(batch)
    }
}
