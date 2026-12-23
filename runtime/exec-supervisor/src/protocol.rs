//! Wire format shared with nahida_bot/core/exec_runner.py and exec_worker.py.
//! The control pipe stays open after the request. EOF then signals cancellation.

use std::collections::BTreeMap;
use std::io::{self, BufRead, Read, Write};
use std::num::{NonZeroU32, NonZeroU64, NonZeroUsize};

use serde::{Deserialize, Serialize};

pub const MAX_REQUEST_BYTES: u64 = 1_048_576;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub command: String,
    // Null is explicit inheritance. Missing fields must not silently enable it.
    #[serde(deserialize_with = "Deserialize::deserialize")]
    pub cwd: Option<String>,
    #[serde(deserialize_with = "Deserialize::deserialize")]
    pub env: Option<BTreeMap<String, String>>,
    pub timeout: f64,
    pub limits: Limits,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Limits {
    pub memory_bytes: NonZeroU64,
    pub reserve_bytes: u64,
    pub interval: f64,
    pub output_bytes: NonZeroUsize,
    pub max_processes: NonZeroUsize,
}

/// Read one bounded line without waiting for the parent to close stdin.
/// Keep using this reader for cancellation so buffered bytes are not lost.
pub fn read_request(input: &mut impl BufRead) -> io::Result<Option<Request>> {
    let mut bytes = Vec::new();
    if input
        .take(MAX_REQUEST_BYTES)
        .read_until(b'\n', &mut bytes)?
        == 0
    {
        return Ok(None);
    }
    if !bytes.ends_with(b"\n") {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "oversized or incomplete supervisor request",
        ));
    }
    let request: Request = serde_json::from_slice(&bytes)
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    if !request.timeout.is_finite()
        || request.timeout <= 0.0
        || !(0.01..=1.0).contains(&request.limits.interval)
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid execution timing",
        ));
    }
    Ok(Some(request))
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum TerminationReason {
    Completed,
    ExitError,
    Timeout,
    MemoryLimitExceeded,
    ProcessLimitExceeded,
    HostMemoryPressure,
    ParentDisconnected,
    SpawnError,
    SupervisorError,
    CleanupFailed,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Response {
    // Windows exit codes may exceed i32, POSIX signal exits are negative.
    #[serde(deserialize_with = "Deserialize::deserialize")]
    pub returncode: Option<i64>,
    pub stdout: String,
    pub stderr: String,
    pub termination_reason: TerminationReason,
    pub truncated: bool,
    pub peak_rss_bytes: u64,
    pub error: String,
    pub started: bool,
    pub cleanup_succeeded: bool,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub cleanup_watch: Vec<(NonZeroU32, f64)>,
}

impl Response {
    /// Write only the control reply here. Command output is encoded as data.
    pub fn write_to(&self, mut output: impl Write) -> io::Result<()> {
        if self
            .cleanup_watch
            .iter()
            .any(|(_, created)| !created.is_finite() || *created <= 0.0)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid process creation time",
            ));
        }
        serde_json::to_writer(&mut output, self)?;
        output.write_all(b"\n")?;
        output.flush()
    }
}
