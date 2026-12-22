use std::io::{self, BufReader, Read};
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::{SystemTime, UNIX_EPOCH};

use nahida_exec_supervisor::protocol::{
    Limits, Request, Response, TerminationReason, read_request,
};
use nahida_exec_supervisor::supervise::supervise;
use serde::Serialize;

static CANCELLED: AtomicBool = AtomicBool::new(false);

#[derive(Serialize)]
struct SelfCheck {
    schema: u32,
    ok: bool,
    platform: &'static str,
    error: String,
}

#[cfg(unix)]
extern "C" fn cancel_signal(_: i32) {
    CANCELLED.store(true, Ordering::Release);
}

#[cfg(unix)]
fn install_signal_handlers() {
    unsafe {
        libc::signal(libc::SIGTERM, cancel_signal as *const () as usize);
        libc::signal(libc::SIGINT, cancel_signal as *const () as usize);
    }
}

#[cfg(not(unix))]
fn install_signal_handlers() {}

fn write_self_check(check: &SelfCheck, code: u8) -> ExitCode {
    let stdout = io::stdout().lock();
    match serde_json::to_writer(stdout, check) {
        Ok(()) => ExitCode::from(code),
        Err(_) => ExitCode::from(1),
    }
}

fn self_check() -> ExitCode {
    let platform_name = if cfg!(windows) {
        "windows"
    } else if cfg!(target_os = "linux") {
        "linux"
    } else {
        "unsupported"
    };
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |elapsed| elapsed.as_nanos());
    let directory = std::env::temp_dir().join(format!(
        "nahida-exec-supervisor-self-check-{}-{nanos}",
        std::process::id()
    ));
    let result = (|| -> Result<(), String> {
        std::fs::create_dir_all(&directory)
            .map_err(|error| format!("cannot create self-check directory: {error}"))?;
        let request = Request {
            command: "exit 0".to_string(),
            cwd: Some(directory.to_string_lossy().into_owned()),
            env: None,
            timeout: 10.0,
            limits: Limits {
                memory_bytes: std::num::NonZeroU64::new(512 * 1024 * 1024).unwrap(),
                reserve_bytes: 0,
                interval: 0.02,
                output_bytes: std::num::NonZeroUsize::new(65_536).unwrap(),
                max_processes: std::num::NonZeroUsize::new(16).unwrap(),
            },
        };
        let response = supervise(&request, &AtomicBool::new(false));
        if response.started
            && response.returncode == Some(0)
            && response.cleanup_succeeded
            && response.termination_reason == TerminationReason::Completed
            && response.error.is_empty()
        {
            Ok(())
        } else {
            Err(format!(
                "self-check command failed: reason={:?} started={} returncode={:?} cleanup={} error={}",
                response.termination_reason,
                response.started,
                response.returncode,
                response.cleanup_succeeded,
                response.error
            ))
        }
    })();
    let _ = std::fs::remove_dir_all(&directory);
    match result {
        Ok(()) => write_self_check(
            &SelfCheck {
                schema: 1,
                ok: true,
                platform: platform_name,
                error: String::new(),
            },
            0,
        ),
        Err(error) => {
            eprintln!("{error}");
            write_self_check(
                &SelfCheck {
                    schema: 1,
                    ok: false,
                    platform: platform_name,
                    error,
                },
                1,
            )
        }
    }
}

fn main() -> ExitCode {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    if arguments == ["--self-check"] {
        return self_check();
    }
    if !arguments.is_empty() {
        eprintln!("usage: nahida-exec-supervisor [--self-check]");
        return ExitCode::from(2);
    }
    let mut input = BufReader::new(io::stdin());
    let request = match read_request(&mut input) {
        Ok(Some(request)) => request,
        Ok(None) => return ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("invalid supervisor request: {error}");
            return ExitCode::from(1);
        }
    };
    install_signal_handlers();
    thread::spawn(move || {
        // stdin belongs only to the control link. EOF or any unexpected
        // byte cancels the command, matching the Python supervisor.
        let mut byte = [0u8; 1];
        let _ = input.read(&mut byte);
        CANCELLED.store(true, Ordering::Release);
    });
    let response: Response = supervise(&request, &CANCELLED);
    if let Err(error) = response.write_to(io::stdout().lock()) {
        eprintln!("failed to write supervisor response: {error}");
        return ExitCode::from(1);
    }
    ExitCode::SUCCESS
}
