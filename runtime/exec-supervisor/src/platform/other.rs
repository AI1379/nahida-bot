//! Non-Linux Unix platforms are not validated for V3 M1 yet.

use std::io::Read;

use crate::platform::{CloseFailure, Closed};
use crate::protocol::Request;

pub(crate) struct Spawned {
    pub command: Managed,
    pub stdout: Box<dyn Read + Send>,
    pub stderr: Box<dyn Read + Send>,
}

pub(crate) struct Managed;

pub(crate) fn spawn(_request: &Request) -> Result<Spawned, String> {
    Err("RuntimeError: the Rust supervisor only supports Linux and Windows".to_string())
}

pub fn process_gone(_: u32, _: f64) -> bool {
    false
}
pub fn tree_rss(_: u32) -> u64 {
    0
}
pub fn kill_descendants(_: u32) {}

pub fn host_available_bytes() -> Result<u64, String> {
    Err("RuntimeError: the Rust supervisor only supports Linux and Windows".to_string())
}

impl Managed {
    pub(crate) fn sample(&mut self) -> Result<(u64, usize), String> {
        Err("RuntimeError: the Rust supervisor only supports Linux and Windows".to_string())
    }

    pub(crate) fn finished(&self) -> bool {
        true
    }

    pub(crate) fn close(&mut self) -> Result<Closed, CloseFailure> {
        Err(CloseFailure {
            message: "RuntimeError: the Rust supervisor only supports Linux and Windows"
                .to_string(),
            watch: Vec::new(),
        })
    }
}
