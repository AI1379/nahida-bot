//! M3 formal Rust startup entrypoint (`nahida-runtime`).
//!
//! Owns process startup, Tokio runtime, CPython initialization, built-in
//! `nahida_exec_native` registration, OS-level instance exclusivity, and
//! SIGINT/SIGTERM signal handling, while delegating application subsystems,
//! plugins, and SQLite writes to the embedded Python `Application`.

mod bridge;
mod cli;
mod host;
mod instance_lock;
mod signals;

use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::OnceLock;

use pyo3::prelude::*;
use pyo3::types::PyTuple;
use pyo3_async_runtimes::TaskLocals;
use serde::Deserialize;
use tokio::sync::mpsc;

use crate::bridge::{call_async, call_async_no_args, call_interruptible, schedule_on_loop};
use crate::cli::{BootstrapOptions, Command, StartOptions, parse_args, usage};
use crate::host::{configure_python_env, nahida_exec_native};
use crate::instance_lock::{InstanceLock, LockError};
use crate::signals::{ShutdownSignal, arm_deadline};

const RUNTIME_VERSION: &str = env!("CARGO_PKG_VERSION");

const EXIT_OK: u8 = 0;
const EXIT_ERROR: u8 = 1;
const EXIT_USAGE: u8 = 2;
const EXIT_LOCKED: u8 = 3;

// Never unlock a live database on a failed stop, driver panic or timeout. The
// OS closes this handle at process exit, including after a clean loop close.
static INSTANCE_LOCK: OnceLock<InstanceLock> = OnceLock::new();

#[derive(Debug, Deserialize)]
struct PrepareResponse {
    ok: bool,
    db_path: Option<String>,
    exit_code: Option<u8>,
    error: Option<String>,
}

fn platform_name() -> &'static str {
    if cfg!(target_os = "windows") {
        "windows"
    } else if cfg!(target_os = "linux") {
        "linux"
    } else {
        std::env::consts::OS
    }
}

fn init_runtime() {
    let mut builder = tokio::runtime::Builder::new_multi_thread();
    builder
        .worker_threads(2)
        .thread_name("nahida-runtime")
        .enable_all();
    pyo3_async_runtimes::tokio::init(builder);
}

/// Initialize built-in modules, CPython interpreter, and the
/// main-thread `asyncio` event loop + `EmbeddedHost` object.
fn init_embedded_python(
    bootstrap: &BootstrapOptions,
) -> Result<(Py<PyAny>, Py<PyAny>, TaskLocals, String), String> {
    let resolved = bootstrap.resolve();

    // Register built-in `nahida_exec_native` BEFORE `Python::initialize()`.
    pyo3::append_to_inittab!(nahida_exec_native);
    Python::initialize();

    let expected_exe = resolved
        .python_exe
        .as_ref()
        .map(|p| p.to_string_lossy().to_string())
        .unwrap_or_default();

    // Configure sys.executable / sys.path, verify built-in module, and
    //    construct the main-thread asyncio loop + Python EmbeddedHost.
    Python::attach(
        |py| -> PyResult<(Py<PyAny>, Py<PyAny>, TaskLocals, String)> {
            configure_python_env(py, &resolved)?;

            let host_mod = py.import("nahida_bot.core.embedded_host")?;
            let host = host_mod.call_method0("EmbeddedHost")?.unbind();

            let asyncio = py.import("asyncio")?;
            let ev_loop = asyncio.call_method0("new_event_loop")?;
            asyncio.call_method1("set_event_loop", (&ev_loop,))?;
            let locals = TaskLocals::new(ev_loop.clone()).copy_context(py)?;
            Ok((host, ev_loop.unbind(), locals, expected_exe))
        },
    )
    .map_err(|e| format!("Embedded Python initialization failed: {e}"))
}

fn stop_event_loop(ev_loop: &Py<PyAny>) -> PyResult<()> {
    Python::attach(|py| -> PyResult<()> {
        let bound = ev_loop.bind(py);
        let stop_fn = bound.getattr("stop")?;
        bound.call_method1("call_soon_threadsafe", (stop_fn,))?;
        Ok(())
    })
}

async fn run_self_check_async(
    host: Py<PyAny>,
    locals: TaskLocals,
    expected_exe: String,
) -> Result<String, String> {
    let raw = call_async(&host, &locals, "self_check", |py| {
        Ok((expected_exe, RUNTIME_VERSION, platform_name())
            .into_pyobject(py)?
            .into_any()
            .unbind())
    })
    .await
    .map_err(|e| format!("self_check failed: {e}"))?;

    Python::attach(|py| raw.extract::<String>(py))
        .map_err(|e| format!("Failed to extract self_check report: {e}"))
}

/// A signal before startup finishes must not race stop_application against a
/// still-running initializer. Only a cancellation we requested is a clean exit.
async fn startup_step(
    host: &Py<PyAny>,
    locals: &TaskLocals,
    signals: &mut mpsc::Receiver<ShutdownSignal>,
    method: &str,
    args: impl FnOnce(Python<'_>) -> PyResult<Py<PyAny>>,
) -> PyResult<Option<Py<PyAny>>> {
    if signals.try_recv().is_ok() {
        return Ok(None);
    }
    let mut interrupted = false;
    let result = call_interruptible(host, locals, method, args, async {
        if let Some(sig) = signals.recv().await {
            interrupted = true;
            forward_signal(host, locals, sig);
        }
    })
    .await;
    if !interrupted {
        return result.map(Some);
    }
    if let Err(err) = result {
        let cancelled = Python::attach(|py| -> PyResult<bool> {
            Ok(err.is_instance(py, &py.import("asyncio")?.getattr("CancelledError")?))
        })?;
        if !cancelled {
            return Err(err);
        }
    }
    Ok(None)
}

fn forward_signal(host: &Py<PyAny>, locals: &TaskLocals, sig: ShutdownSignal) {
    if let Err(err) = schedule_on_loop(host, locals, "request_shutdown", Some(sig.as_python_name()))
    {
        eprintln!("Failed to forward {sig:?}: {err}");
    }
}

/// The application must not open storage or start consumers until this succeeds.
async fn prepare_instance(
    host: &Py<PyAny>,
    locals: &TaskLocals,
    expected_exe: String,
    opts: &StartOptions,
    signals: &mut mpsc::Receiver<ShutdownSignal>,
) -> Result<Option<PrepareResponse>, String> {
    let payload_json = serde_json::to_string(&opts.payload).map_err(|e| e.to_string())?;
    let Some(response) = startup_step(host, locals, signals, "prepare_startup", |py| {
        Ok((payload_json, expected_exe)
            .into_pyobject(py)?
            .into_any()
            .unbind())
    })
    .await
    .map_err(|e| e.to_string())?
    else {
        return Ok(None);
    };
    let raw = Python::attach(|py| response.extract::<String>(py)).map_err(|e| e.to_string())?;
    serde_json::from_str(&raw)
        .map(Some)
        .map_err(|e| format!("Invalid prepare_startup JSON: {e}"))
}

fn lock_instance(prep: PrepareResponse) -> Result<(), u8> {
    if !prep.ok {
        if let Some(err) = prep.error
            && !err.is_empty()
        {
            eprintln!("{err}");
        }
        return Err(prep.exit_code.unwrap_or(EXIT_ERROR));
    }

    let db_path = match prep.db_path {
        Some(p) if !p.is_empty() => PathBuf::from(p),
        _ => {
            eprintln!("prepare_startup did not return a valid db_path");
            return Err(EXIT_ERROR);
        }
    };

    let lock = InstanceLock::acquire(&db_path).map_err(|err| {
        eprintln!("{err}");
        match err {
            LockError::AlreadyLocked { .. } => EXIT_LOCKED,
            LockError::Io { .. } => EXIT_ERROR,
        }
    })?;
    INSTANCE_LOCK.set(lock).map_err(|_| EXIT_LOCKED)
}

async fn run_start_async(
    host: Py<PyAny>,
    locals: TaskLocals,
    expected_exe: String,
    opts: StartOptions,
    mut signals: mpsc::Receiver<ShutdownSignal>,
) -> u8 {
    match prepare_instance(&host, &locals, expected_exe, &opts, &mut signals).await {
        Ok(Some(prep)) => {
            if let Err(exit_code) = lock_instance(prep) {
                return exit_code;
            }
        }
        Ok(None) => return EXIT_OK,
        Err(err) => {
            eprintln!("Startup preparation failed: {err}");
            return EXIT_ERROR;
        }
    }

    let started = startup_step(&host, &locals, &mut signals, "start_application", |py| {
        Ok(PyTuple::empty(py).into_any().unbind())
    })
    .await;
    let mut exit_code = EXIT_OK;
    let force_abort = match started {
        Err(err) => {
            arm_deadline(opts.shutdown_timeout);
            eprintln!("Application startup failed: {err}");
            exit_code = EXIT_ERROR;
            true
        }
        Ok(None) => true,
        Ok(Some(_)) => tokio::select! {
            Some(sig) = signals.recv() => {
                forward_signal(&host, &locals, sig);
                sig == ShutdownSignal::Terminate
            }
            result = call_async_no_args(&host, &locals, "wait_shutdown_event") => {
                arm_deadline(opts.shutdown_timeout);
                if let Err(err) = result {
                    eprintln!("Waiting for shutdown failed: {err}");
                    exit_code = EXIT_ERROR;
                }
                exit_code != EXIT_OK
            }
        },
    };

    // One budget covers stop, task draining, and loop close on every path.
    // A second Ctrl+C / SIGTERM still escalates drain into abort.
    let stop_fut = call_async(&host, &locals, "stop_application", |py| {
        Ok((force_abort,).into_pyobject(py)?.into_any().unbind())
    });
    tokio::pin!(stop_fut);

    loop {
        tokio::select! {
            res = &mut stop_fut => {
                if let Err(e) = res {
                    eprintln!("Application shutdown failed: {e}");
                    exit_code = EXIT_ERROR;
                }
                break;
            }
            Some(sig) = signals.recv() => forward_signal(&host, &locals, sig),
        }
    }

    if let Err(err) = call_async_no_args(&host, &locals, "drain_remaining_tasks").await {
        eprintln!("Draining remaining tasks failed: {err}");
        exit_code = EXIT_ERROR;
    }
    exit_code
}

fn run_with_loop<F>(bootstrap: &BootstrapOptions, task_factory: F) -> Result<u8, String>
where
    F: FnOnce(
            Py<PyAny>,
            TaskLocals,
            String,
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = u8> + Send>>
        + Send
        + 'static,
{
    let (host, ev_loop, locals, expected_exe) = init_embedded_python(bootstrap)?;
    let stop_loop = Python::attach(|py| ev_loop.clone_ref(py));

    let rt = pyo3_async_runtimes::tokio::get_runtime();
    let driver = rt.spawn(task_factory(host, locals, expected_exe));
    let (tx, mut rx) = tokio::sync::oneshot::channel();
    rt.spawn(async move {
        // Always wake the loop, even if the driver panicked. Publish the result
        // first: an independently stopped loop must never wait for dead tasks.
        let _ = tx.send(driver.await);
        if let Err(err) = stop_event_loop(&stop_loop) {
            eprintln!("Failed to stop main asyncio loop: {err}");
            std::process::exit(EXIT_ERROR.into());
        }
    });

    let loop_res = Python::attach(|py| -> PyResult<()> {
        let bound = ev_loop.bind(py);
        bound.call_method0("run_forever")?;
        bound.call_method0("close")?;
        Ok(())
    });

    if let Err(e) = loop_res {
        return Err(format!("Main asyncio event loop exited with error: {e}"));
    }
    rx.try_recv()
        .map_err(|_| "Main asyncio event loop stopped before driver completion".to_string())?
        .map_err(|e| format!("Runtime driver task panicked: {e}"))
}

fn main() -> ExitCode {
    let command = match parse_args(std::env::args().skip(1)) {
        Ok(cmd) => cmd,
        Err(err) => {
            eprintln!("{err}\n\n{}", usage());
            return ExitCode::from(EXIT_USAGE);
        }
    };

    match command {
        Command::Help => {
            print!("{}", usage());
            ExitCode::from(EXIT_OK)
        }
        Command::Version => {
            println!("nahida-runtime {RUNTIME_VERSION} ({})", platform_name());
            ExitCode::from(EXIT_OK)
        }
        Command::SelfCheck(bootstrap) => {
            init_runtime();
            match run_with_loop(&bootstrap, move |host, locals, expected_exe| {
                Box::pin(async move {
                    match run_self_check_async(host, locals, expected_exe).await {
                        Ok(json_report) => {
                            println!("{json_report}");
                            EXIT_OK
                        }
                        Err(err) => {
                            eprintln!("{err}");
                            EXIT_ERROR
                        }
                    }
                })
            }) {
                Ok(code) => ExitCode::from(code),
                Err(err) => {
                    eprintln!("{err}");
                    ExitCode::from(EXIT_ERROR)
                }
            }
        }
        Command::Start(opts) => {
            init_runtime();
            // Register before importing Python's signal module. Otherwise on
            // Unix signal-hook can chain Python's KeyboardInterrupt handler.
            let signals = match signals::listen(opts.shutdown_timeout) {
                Ok(signals) => signals,
                Err(err) => {
                    eprintln!("Failed to register signal handlers: {err}");
                    return ExitCode::from(EXIT_ERROR);
                }
            };
            let bootstrap = opts.bootstrap.clone();
            match run_with_loop(&bootstrap, move |host, locals, expected_exe| {
                Box::pin(run_start_async(host, locals, expected_exe, opts, signals))
            }) {
                Ok(code) => ExitCode::from(code),
                Err(err) => {
                    eprintln!("{err}");
                    ExitCode::from(EXIT_ERROR)
                }
            }
        }
    }
}
