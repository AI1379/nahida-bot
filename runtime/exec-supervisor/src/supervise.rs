//! Platform-independent one-shot supervision over the shared wire protocol.

use std::num::NonZeroU32;
use std::sync::Arc;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, channel};
use std::thread;
use std::time::{Duration, Instant};

use crate::platform::{self, CloseFailure, Closed, Managed, Stream};
use crate::protocol::{Limits, Request, Response, TerminationReason};
use crate::{Sample, stop_reason};

struct CaptureState {
    data: Vec<u8>,
    truncated: bool,
    error: String,
}

struct OutputCapture {
    state: Arc<Mutex<CaptureState>>,
    done: Receiver<()>,
}

impl OutputCapture {
    fn start(mut stream: Stream, limit: usize) -> Self {
        let state = Arc::new(Mutex::new(CaptureState {
            data: Vec::new(),
            truncated: false,
            error: String::new(),
        }));
        let (sender, receiver) = channel();
        let shared = Arc::clone(&state);
        thread::spawn(move || {
            let mut chunk = [0u8; 16_384];
            loop {
                match stream.read(&mut chunk) {
                    Ok(0) => break,
                    Ok(count) => {
                        let mut state = shared
                            .lock()
                            .unwrap_or_else(|poisoned| poisoned.into_inner());
                        let remaining = limit.saturating_sub(state.data.len());
                        let keep = count.min(remaining);
                        state.data.extend_from_slice(&chunk[..keep]);
                        if count > remaining {
                            state.truncated = true;
                        }
                    }
                    Err(error) => {
                        let mut state = shared
                            .lock()
                            .unwrap_or_else(|poisoned| poisoned.into_inner());
                        state.error = format!("Output capture failed: {error}");
                        break;
                    }
                }
            }
            let _ = sender.send(());
        });
        Self {
            state,
            done: receiver,
        }
    }

    fn finish(&self) -> (String, bool, String) {
        let mut timed_out = false;
        if self.done.recv_timeout(Duration::from_secs(1)).is_err() {
            let mut state = self
                .state
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            state.error = "Command output pipe remained open after cleanup".to_string();
            state.truncated = true;
            timed_out = true;
        }
        let state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        (
            String::from_utf8_lossy(&state.data).into_owned(),
            state.truncated || timed_out,
            state.error.clone(),
        )
    }
}

fn empty_response() -> Response {
    Response {
        returncode: None,
        stdout: String::new(),
        stderr: String::new(),
        termination_reason: TerminationReason::Completed,
        truncated: false,
        peak_rss_bytes: 0,
        error: String::new(),
        started: false,
        cleanup_succeeded: true,
        cleanup_watch: Vec::new(),
    }
}

fn failed(reason: TerminationReason, error: String) -> Response {
    let mut response = empty_response();
    response.termination_reason = reason;
    response.error = error;
    response
}

/// Run one request to completion, always returning a reply unless the
/// supervisor itself is terminated. A command failure is reported as data.
pub fn supervise(request: &Request, cancelled: &AtomicBool) -> Response {
    let limits = &request.limits;
    let deadline = Instant::now() + Duration::from_secs_f64(request.timeout);
    if cancelled.load(Ordering::Acquire) {
        return failed(TerminationReason::ParentDisconnected, String::new());
    }
    match platform::host_available_bytes() {
        Ok(available) if available < limits.reserve_bytes => {
            return failed(TerminationReason::HostMemoryPressure, String::new());
        }
        Ok(_) => {}
        Err(error) => return failed(TerminationReason::SpawnError, error),
    }
    let platform::Spawned {
        mut command,
        stdout,
        stderr,
    } = match platform::spawn(request) {
        Ok(spawned) => spawned,
        Err(error) => return failed(TerminationReason::SpawnError, error),
    };
    let mut result = empty_response();
    result.started = true;
    let captures = [
        OutputCapture::start(stdout, limits.output_bytes.get()),
        OutputCapture::start(stderr, limits.output_bytes.get()),
    ];
    let outcome = wait_for_stop(
        &mut command,
        limits,
        cancelled,
        deadline,
        &mut result.peak_rss_bytes,
    );
    result.termination_reason = outcome.reason;
    result.error = outcome.error;
    apply_close(&mut result, command.close());
    finish_captures(&mut result, &captures);
    if result.termination_reason == TerminationReason::Timeout
        && result.returncode == Some(0)
        && result.started
        && result.cleanup_succeeded
    {
        result.termination_reason = TerminationReason::Completed;
    }
    if result.termination_reason == TerminationReason::Completed
        && matches!(result.returncode, Some(code) if code != 0)
    {
        result.termination_reason = TerminationReason::ExitError;
    }
    result
}

struct StopOutcome {
    reason: TerminationReason,
    error: String,
}

/// Poll the owned command tree until a typed stop reason is reached.
fn wait_for_stop(
    command: &mut Managed,
    limits: &Limits,
    cancelled: &AtomicBool,
    deadline: Instant,
    peak_rss_bytes: &mut u64,
) -> StopOutcome {
    let interval = Duration::from_secs_f64(limits.interval);
    let mut next_sample = Instant::now();
    loop {
        if cancelled.load(Ordering::Acquire) {
            return StopOutcome {
                reason: TerminationReason::ParentDisconnected,
                error: String::new(),
            };
        }
        let now = Instant::now();
        if now >= next_sample {
            let sampled = command.sample();
            let available = platform::host_available_bytes();
            match (sampled, available) {
                (Ok((rss_bytes, process_count)), Ok(available_bytes)) => {
                    *peak_rss_bytes = (*peak_rss_bytes).max(rss_bytes);
                    let sample = Sample {
                        parent_disconnected: cancelled.load(Ordering::Acquire),
                        rss_bytes,
                        process_count,
                        available_bytes,
                        deadline_reached: Instant::now() >= deadline,
                        finished: command.finished(),
                    };
                    if let Some(reason) = stop_reason(limits, sample) {
                        return StopOutcome {
                            reason,
                            error: String::new(),
                        };
                    }
                }
                (Err(error), _) | (_, Err(error)) => {
                    return StopOutcome {
                        reason: TerminationReason::SupervisorError,
                        error,
                    };
                }
            }
            next_sample = Instant::now() + interval;
        }
        // Wake promptly for cancellation while still sampling at `interval`.
        let wait = next_sample
            .saturating_duration_since(Instant::now())
            .min(Duration::from_millis(5));
        if !wait.is_zero() {
            thread::sleep(wait);
        }
    }
}

fn apply_close(result: &mut Response, close: Result<Closed, CloseFailure>) {
    match close {
        Ok(closed) => result.returncode = closed.returncode,
        Err(failure) => {
            result.returncode = None;
            result.cleanup_succeeded = false;
            result.termination_reason = TerminationReason::CleanupFailed;
            result.error = failure.message;
            result.cleanup_watch = failure
                .watch
                .into_iter()
                .filter_map(|(pid, created)| NonZeroU32::new(pid).map(|pid| (pid, created)))
                .collect();
        }
    }
}

fn finish_captures(result: &mut Response, captures: &[OutputCapture]) {
    for (key, capture) in ["stdout", "stderr"].into_iter().zip(captures) {
        let (text, truncated, error) = capture.finish();
        if key == "stdout" {
            result.stdout = text;
        } else {
            result.stderr = text;
        }
        result.truncated |= truncated;
        if !error.is_empty() {
            result.error = error;
            result.cleanup_succeeded = false;
            result.cleanup_watch.clear();
            if result.termination_reason == TerminationReason::Completed {
                result.termination_reason = TerminationReason::CleanupFailed;
            }
        }
    }
}
