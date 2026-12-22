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
pub(crate) use windows::{Managed, Spawned, host_available_bytes, spawn};

#[cfg(all(unix, target_os = "linux"))]
mod linux;
#[cfg(all(unix, target_os = "linux"))]
pub(crate) use linux::{Managed, Spawned, host_available_bytes, spawn};

#[cfg(all(unix, not(target_os = "linux")))]
mod other;
#[cfg(all(unix, not(target_os = "linux")))]
pub(crate) use other::{Managed, Spawned, host_available_bytes, spawn};
