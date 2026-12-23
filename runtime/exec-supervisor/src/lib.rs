//! One-shot command supervision. The caller still owns admission and retries.
//! The binary owns exactly one command tree and reports structured evidence.

mod platform;
pub mod protocol;
pub mod supervise;

/// Client-side observations use the very same process identities as the worker.
pub use platform::{host_available_bytes, kill_descendants, process_gone, tree_rss};

use protocol::{Limits, TerminationReason};

/// Inputs to one poll, supplied by the platform driver. A deadline is monotonic.
#[derive(Clone, Copy, Debug, Default)]
pub struct Sample {
    pub parent_disconnected: bool,
    pub rss_bytes: u64,
    pub process_count: usize,
    pub available_bytes: u64,
    pub deadline_reached: bool,
    pub finished: bool,
}

/// Match exec_worker.stop_reason's precedence when several events coincide.
/// A normal stop is provisional until close returns the exit code and cleanup proof.
pub fn stop_reason(limits: &Limits, sample: Sample) -> Option<TerminationReason> {
    use TerminationReason::*;

    if sample.parent_disconnected {
        Some(ParentDisconnected)
    } else if sample.rss_bytes > limits.memory_bytes.get() {
        Some(MemoryLimitExceeded)
    } else if sample.process_count > limits.max_processes.get() {
        Some(ProcessLimitExceeded)
    } else if sample.available_bytes < limits.reserve_bytes {
        Some(HostMemoryPressure)
    } else if sample.finished {
        Some(Completed)
    } else if sample.deadline_reached {
        Some(Timeout)
    } else {
        None
    }
}
