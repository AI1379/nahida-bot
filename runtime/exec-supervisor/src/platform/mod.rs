//! Platform process ownership for the one-shot command supervisor.

use std::io::Read;

pub(crate) type Stream = Box<dyn Read + Send>;

pub(crate) struct Closed {
    pub returncode: Option<i64>,
}

pub(crate) struct CloseFailure {
    pub message: String,
    pub watch: Vec<(u32, f64)>,
}

#[cfg(windows)]
mod windows;
#[cfg(windows)]
pub(crate) use windows::{Managed, Spawned, spawn};
#[cfg(windows)]
pub use windows::{host_available_bytes, kill_descendants, process_gone, tree_rss};

#[cfg(all(unix, target_os = "linux"))]
mod linux;
#[cfg(all(unix, target_os = "linux"))]
pub(crate) use linux::{Managed, Spawned, spawn};
#[cfg(target_os = "linux")]
pub use linux::{host_available_bytes, kill_descendants, process_gone, tree_rss};

#[cfg(all(unix, not(target_os = "linux")))]
mod other;
#[cfg(all(unix, not(target_os = "linux")))]
pub(crate) use other::{Managed, Spawned, spawn};
#[cfg(all(unix, not(target_os = "linux")))]
pub use other::{host_available_bytes, kill_descendants, process_gone, tree_rss};

fn tree(root: u32, pairs: impl Iterator<Item = (u32, u32)>) -> Vec<u32> {
    let mut children = std::collections::HashMap::<u32, Vec<u32>>::new();
    for (pid, parent) in pairs {
        children.entry(parent).or_default().push(pid);
    }
    let mut ids = vec![root];
    let mut i = 0;
    while i < ids.len() {
        if let Some(group) = children.remove(&ids[i]) {
            ids.extend(group.into_iter().filter(|pid| *pid != root));
        }
        i += 1;
    }
    ids
}
