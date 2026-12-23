//! M2b isolated Rust-embedding-CPython feasibility probe.
//!
//! Architecture verified here (see `docs/design/nahida-v3-architecture.md` §4 & §8.5):
//! - Main thread owns a single CPython interpreter and long-lived `asyncio` loop.
//! - Rust registers built-in `_nahida_embed_host` and `nahida_exec_native` modules
//!   BEFORE `Python::initialize()` so no duplicate disk wheels are loaded.
//! - Tokio worker threads drive real unmodified `EchoPlugin` and `TodoPlugin`
//!   handlers across threads, exercising bidirectional Rust -> Python -> Rust
//!   reentrant CAS under a 1-slot tool semaphore, multi-account `ContextVar`
//!   isolation, handle revocation, cancel/completion races, and reload leak checks.

mod host;

use std::ffi::CString;
use std::process::ExitCode;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use host::HostCore;
use pyo3::prelude::*;
use pyo3::types::{PyList, PyModule, PyTuple};
use pyo3_async_runtimes::TaskLocals;
use serde::Serialize;
use serde_json::{Value, json};

const HARNESS_PY: &str = include_str!("harness.py");

#[derive(Debug)]
struct Args {
    repo_root: String,
    python_exe: String,
    site_packages: Vec<String>,
    supervisor_path: String,
}

fn parse_args() -> Result<Args, String> {
    let mut repo_root = String::new();
    let mut python_exe = String::new();
    let mut site_packages = Vec::new();
    let mut supervisor_path = String::new();
    let mut iter = std::env::args().skip(1);
    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--repo-root" => repo_root = iter.next().ok_or("Missing --repo-root value")?,
            "--python-exe" => python_exe = iter.next().ok_or("Missing --python-exe value")?,
            "--site-packages" => {
                site_packages.push(iter.next().ok_or("Missing --site-packages value")?)
            }
            "--supervisor" => supervisor_path = iter.next().ok_or("Missing --supervisor value")?,
            other => return Err(format!("Unknown argument: {other}")),
        }
    }
    if repo_root.is_empty() || python_exe.is_empty() {
        return Err("Both --repo-root and --python-exe are required".into());
    }
    Ok(Args {
        repo_root,
        python_exe,
        site_packages,
        supervisor_path,
    })
}

#[derive(Serialize)]
struct ScenarioReport {
    name: &'static str,
    passed: bool,
    duration_ms: f64,
    details: Value,
}

#[derive(Serialize)]
struct ProbeReport {
    ok: bool,
    platform: &'static str,
    init_ms: f64,
    total_ms: f64,
    scenarios: Vec<ScenarioReport>,
}

static NEXT_INVOCATION_ID: AtomicU64 = AtomicU64::new(1);

/// RAII guard that propagates Rust future cancellation (drop) to the Python
/// `asyncio.Task` on the main event loop.
///
/// Key M2b finding: dropping a `pyo3_async_runtimes::into_future_with_locals`
/// future alone does NOT cancel the underlying Python task.
struct PyCancelGuard {
    probe: Py<PyAny>,
    event_loop: Py<PyAny>,
    inv_id: u64,
    completed: bool,
}

impl Drop for PyCancelGuard {
    fn drop(&mut self) {
        if self.completed {
            return;
        }
        let _ = Python::attach(|py| -> PyResult<()> {
            let cancel_fn = self.probe.bind(py).getattr("cancel_tracked")?;
            self.event_loop
                .bind(py)
                .call_method1("call_soon_threadsafe", (cancel_fn, self.inv_id))?;
            Ok(())
        });
    }
}

/// Call an async method on `probe` from Tokio onto the main thread's asyncio loop,
/// propagating Rust drop/cancellation cleanly to the Python task.
async fn call_async(
    probe: &Py<PyAny>,
    locals: &TaskLocals,
    method: &str,
    build_args: impl FnOnce(Python<'_>) -> PyResult<Py<PyAny>>,
) -> PyResult<Py<PyAny>> {
    let inv_id = NEXT_INVOCATION_ID.fetch_add(1, Ordering::Relaxed);
    let (future, mut guard) = Python::attach(|py| -> PyResult<_> {
        let args = build_args(py)?;
        let coro = probe.bind(py).call_method1(
            "run_tracked",
            (inv_id, method, args.bind(py).cast::<PyTuple>()?),
        )?;
        let fut = pyo3_async_runtimes::into_future_with_locals(locals, coro)?;
        let guard = PyCancelGuard {
            probe: probe.clone_ref(py),
            event_loop: locals.event_loop(py).unbind(),
            inv_id,
            completed: false,
        };
        Ok((fut, guard))
    })?;
    let res = future.await;
    guard.completed = true;
    res
}

async fn call_async_no_args(
    probe: &Py<PyAny>,
    locals: &TaskLocals,
    method: &str,
) -> PyResult<Py<PyAny>> {
    call_async(probe, locals, method, |py| {
        Ok(PyTuple::empty(py).into_any().unbind())
    })
    .await
}

async fn run_all_scenarios(
    core: Arc<HostCore>,
    probe: Py<PyAny>,
    locals: TaskLocals,
    args: Args,
) -> Result<Vec<ScenarioReport>, String> {
    let mut scenarios = Vec::new();

    // ── 1. Environment parity & built-in nahida_exec_native ──────────────────
    let t0 = Instant::now();
    let env_raw: String = {
        let py_exe = args.python_exe.clone();
        let sup = args.supervisor_path.clone();
        let res = call_async(&probe, &locals, "check_environment", |py| {
            Ok((py_exe, sup).into_pyobject(py)?.into_any().unbind())
        })
        .await
        .map_err(|e| format!("env_parity failed: {e}"))?;
        Python::attach(|py| res.extract::<String>(py)).map_err(|e| e.to_string())?
    };
    let env_details: Value = serde_json::from_str(&env_raw).map_err(|e| e.to_string())?;
    scenarios.push(ScenarioReport {
        name: "env_parity_and_builtin_exec",
        passed: true,
        duration_ms: t0.elapsed().as_secs_f64() * 1000.0,
        details: env_details,
    });

    // ── 2. Real unmodified EchoPlugin (concurrent + post-disable rejection) ──
    let t0 = Instant::now();
    core.activate_plugin("echo");
    core.activate_plugin("todo");
    call_async_no_args(&probe, &locals, "load_plugins")
        .await
        .map_err(|e| format!("load_plugins failed: {e}"))?;

    let (h_echo_1, _) = core.issue_handle("echo", "user:alice").unwrap();
    let (h_echo_2, _) = core.issue_handle("echo", "user:bob").unwrap();
    let f1 = call_async(&probe, &locals, "invoke_echo", |py| {
        Ok((h_echo_1, "sess-1", "ping", "")
            .into_pyobject(py)?
            .into_any()
            .unbind())
    });
    let f2 = call_async(&probe, &locals, "invoke_echo", |py| {
        Ok((h_echo_2, "sess-2", "echo", "hello-m2b")
            .into_pyobject(py)?
            .into_any()
            .unbind())
    });
    let (r1, r2) = tokio::try_join!(f1, f2).map_err(|e| format!("echo invoke failed: {e}"))?;
    let (s1, s2): (String, String) =
        Python::attach(|py| Ok::<_, PyErr>((r1.extract(py)?, r2.extract(py)?)))
            .map_err(|e| e.to_string())?;
    core.revoke_handle(h_echo_1);
    core.revoke_handle(h_echo_2);
    if s1 != "pong" || s2 != "hello-m2b" {
        return Err(format!("Unexpected echo responses: {s1:?}, {s2:?}"));
    }

    // Revoked handle must be rejected before invoking handler.
    let stale_err = call_async(&probe, &locals, "invoke_echo", |py| {
        Ok((h_echo_1, "sess-1", "ping", "")
            .into_pyobject(py)?
            .into_any()
            .unbind())
    })
    .await;
    if stale_err.is_ok() {
        return Err("Expected revoked echo handle to be rejected".into());
    }
    scenarios.push(ScenarioReport {
        name: "echo_unmodified_concurrent",
        passed: true,
        duration_ms: t0.elapsed().as_secs_f64() * 1000.0,
        details: json!({"ping": s1, "echo": s2, "revoked_handle_rejected": true}),
    });

    // ── 3. Real unmodified TodoPlugin: 1-slot bidirectional reentrant CAS ────
    let t0 = Instant::now();
    // Hold the ONLY tool slot while Python awaits Rust CAS callback!
    let cas_times_us = {
        let mut samples = Vec::new();
        let op_id = "m2b-op-1";
        let add_payload =
            json!({"title": "Verify M2b embedding", "operation_id": op_id}).to_string();

        // First create (succeeds via CAS None -> task).
        let create_resp: Value = {
            let _permit = core.tool_slots.acquire().await.unwrap();
            let (h, _) = core.issue_handle("todo", "user:alice").unwrap();
            let c_start = Instant::now();
            let raw = call_async(&probe, &locals, "invoke_todo_tool", |py| {
                Ok((h, "todo_add", add_payload.clone())
                    .into_pyobject(py)?
                    .into_any()
                    .unbind())
            })
            .await
            .map_err(|e| format!("todo_add failed: {e}"))?;
            samples.push(c_start.elapsed().as_secs_f64() * 1_000_000.0);
            core.revoke_handle(h);
            let s: String =
                Python::attach(|py| raw.extract::<String>(py)).map_err(|e| e.to_string())?;
            serde_json::from_str(&s).map_err(|e| format!("todo_add json: {e}: {s}"))?
        };
        let task_id = create_resp["task"]["id"]
            .as_str()
            .ok_or("Missing task.id")?
            .to_string();
        let rev = create_resp["task"]["revision"]
            .as_i64()
            .ok_or("Missing task.revision")?;

        // Idempotent retry with same operation_id (CAS returns false, returns existing).
        let retry_resp: Value = {
            let _permit = core.tool_slots.acquire().await.unwrap();
            let (h, _) = core.issue_handle("todo", "user:alice").unwrap();
            let c_start = Instant::now();
            let raw = call_async(&probe, &locals, "invoke_todo_tool", |py| {
                Ok((h, "todo_add", add_payload.clone())
                    .into_pyobject(py)?
                    .into_any()
                    .unbind())
            })
            .await
            .map_err(|e| format!("todo_add retry failed: {e}"))?;
            samples.push(c_start.elapsed().as_secs_f64() * 1_000_000.0);
            core.revoke_handle(h);
            let s: String =
                Python::attach(|py| raw.extract::<String>(py)).map_err(|e| e.to_string())?;
            serde_json::from_str(&s).map_err(|e| format!("todo_add retry json: {e}: {s}"))?
        };
        if retry_resp["task"]["id"].as_str() != Some(task_id.as_str()) {
            return Err("Idempotent todo_add returned different task id".into());
        }

        // Account isolation: user:bob sees 0 tasks.
        let bob_list: Value = {
            let _permit = core.tool_slots.acquire().await.unwrap();
            let (h, _) = core.issue_handle("todo", "user:bob").unwrap();
            let raw = call_async(&probe, &locals, "invoke_todo_tool", |py| {
                Ok((h, "todo_list", "{}")
                    .into_pyobject(py)?
                    .into_any()
                    .unbind())
            })
            .await
            .map_err(|e| format!("bob todo_list failed: {e}"))?;
            core.revoke_handle(h);
            let s: String =
                Python::attach(|py| raw.extract::<String>(py)).map_err(|e| e.to_string())?;
            serde_json::from_str(&s).map_err(|e| e.to_string())?
        };
        if !bob_list["items"].as_array().is_some_and(Vec::is_empty) {
            return Err(format!("Account isolation broken: bob saw {bob_list}"));
        }

        // Update with valid revision succeeds; stale revision fails.
        let update_payload = json!({
            "task_id": task_id,
            "expected_revision": rev,
            "status": "done",
            "operation_id": "m2b-upd-1"
        })
        .to_string();
        let upd_resp: Value = {
            let _permit = core.tool_slots.acquire().await.unwrap();
            let (h, _) = core.issue_handle("todo", "user:alice").unwrap();
            let c_start = Instant::now();
            let raw = call_async(&probe, &locals, "invoke_todo_tool", |py| {
                Ok((h, "todo_update", update_payload)
                    .into_pyobject(py)?
                    .into_any()
                    .unbind())
            })
            .await
            .map_err(|e| format!("todo_update failed: {e}"))?;
            samples.push(c_start.elapsed().as_secs_f64() * 1_000_000.0);
            core.revoke_handle(h);
            let s: String =
                Python::attach(|py| raw.extract::<String>(py)).map_err(|e| e.to_string())?;
            serde_json::from_str(&s).map_err(|e| format!("todo_update json: {e}: {s}"))?
        };
        if upd_resp["task"]["status"].as_str() != Some("done")
            || upd_resp["task"]["revision"].as_i64() != Some(rev + 1)
        {
            return Err(format!("Unexpected todo_update response: {upd_resp}"));
        }

        let stale_payload = json!({
            "task_id": task_id,
            "expected_revision": rev,
            "title": "Stale edit",
            "operation_id": "m2b-upd-stale"
        })
        .to_string();
        let stale_text: String = {
            let _permit = core.tool_slots.acquire().await.unwrap();
            let (h, _) = core.issue_handle("todo", "user:alice").unwrap();
            let raw = call_async(&probe, &locals, "invoke_todo_tool", |py| {
                Ok((h, "todo_update", stale_payload)
                    .into_pyobject(py)?
                    .into_any()
                    .unbind())
            })
            .await
            .map_err(|e| format!("stale todo_update failed: {e}"))?;
            core.revoke_handle(h);
            Python::attach(|py| raw.extract::<String>(py)).map_err(|e| e.to_string())?
        };
        if !stale_text.starts_with("Error:") {
            return Err(format!("Expected stale revision error, got: {stale_text}"));
        }

        if core.kv_len("todo").await != 1 {
            return Err("Expected exactly 1 stored todo item in Rust KV".into());
        }
        samples
    };
    scenarios.push(ScenarioReport {
        name: "todo_reentrant_cas_single_slot",
        passed: true,
        duration_ms: t0.elapsed().as_secs_f64() * 1000.0,
        details: json!({
            "tool_concurrency_limit": 1,
            "kv_items": 1,
            "cas_attempts": core.metrics.cas_attempts.load(Ordering::Relaxed),
            "cas_applied": core.metrics.cas_applied.load(Ordering::Relaxed),
            "roundtrip_us": cas_times_us,
        }),
    });

    // ── 4. Concurrent accounts, exception, cancellation & leaked handle ──────
    let t0 = Instant::now();
    let (h_a, _) = core.issue_handle("todo", "user:alice").unwrap();
    let (h_b, _) = core.issue_handle("todo", "user:bob").unwrap();
    let (h_c, _) = core.issue_handle("todo", "user:carol").unwrap();
    let fa = call_async(&probe, &locals, "invoke_concurrent_probe", |py| {
        Ok((h_a, "capture_handle", 30u64)
            .into_pyobject(py)?
            .into_any()
            .unbind())
    });
    let fb = call_async(&probe, &locals, "invoke_concurrent_probe", |py| {
        Ok((h_b, "raise", 15u64).into_pyobject(py)?.into_any().unbind())
    });
    let fc = tokio::time::timeout(
        Duration::from_millis(15),
        call_async(&probe, &locals, "invoke_concurrent_probe", |py| {
            Ok((h_c, "ok", 500u64).into_pyobject(py)?.into_any().unbind())
        }),
    );
    let (ra, rb, rc) = tokio::join!(fa, fb, fc);
    core.revoke_handle(h_a);
    core.revoke_handle(h_b);
    core.revoke_handle(h_c);

    let sa: String = Python::attach(|py| ra?.extract(py)).map_err(|e: PyErr| e.to_string())?;
    if sa != "ok:user:alice" {
        return Err(format!("Unexpected alice result: {sa}"));
    }
    if rb.is_ok() {
        return Err("Expected bob's synthetic exception to propagate".into());
    }
    if rc.is_ok() {
        return Err("Expected carol's task to time out / cancel".into());
    }
    // Give asyncio a tick to process cancellation cleanup.
    tokio::time::sleep(Duration::from_millis(20)).await;

    // Leaked handle captured during handler must be rejected after revocation.
    let leaked_rejected: bool = {
        let res = call_async_no_args(&probe, &locals, "try_leaked_handle_write")
            .await
            .map_err(|e| format!("try_leaked_handle_write failed: {e}"))?;
        Python::attach(|py| res.extract::<bool>(py)).map_err(|e| e.to_string())?
    };
    if !leaked_rejected {
        return Err("Leaked handle unexpectedly succeeded in writing!".into());
    }
    let ctx_clean: bool =
        Python::attach(|py| probe.bind(py).call_method0("context_is_clean")?.extract())
            .map_err(|e: PyErr| e.to_string())?;
    if !ctx_clean {
        return Err("ContextVar was not restored after concurrent calls".into());
    }
    scenarios.push(ScenarioReport {
        name: "concurrent_accounts_cancel_and_revocation",
        passed: true,
        duration_ms: t0.elapsed().as_secs_f64() * 1000.0,
        details: json!({
            "alice_ok": true,
            "bob_exception_isolated": true,
            "carol_cancelled": true,
            "leaked_handle_rejected": true,
            "context_vars_clean": true,
        }),
    });

    // ── 5. Race: Rust cancel vs Python completion vs generation bump ─────────
    let t0 = Instant::now();
    let mut race_completed = 0u32;
    let mut race_cancelled = 0u32;
    let mut race_rejected = 0u32;
    for i in 0..20u64 {
        core.activate_plugin("todo");
        let (h, _) = core.issue_handle("todo", "user:race").unwrap();
        let core_clone = core.clone();
        let delay = (i % 5) * 2;
        let fut = call_async(&probe, &locals, "invoke_concurrent_probe", |py| {
            Ok((h, "write", delay).into_pyobject(py)?.into_any().unbind())
        });
        let bumper = async move {
            tokio::time::sleep(Duration::from_millis((i % 4) * 2)).await;
            core_clone.deactivate_plugin("todo");
        };
        let outcome = tokio::select! {
            res = fut => Some(res),
            _ = bumper => {
                // Generation bumped concurrently; allow brief cancellation window.
                None
            }
        };
        core.revoke_handle(h);
        match outcome {
            Some(Ok(_)) => race_completed += 1,
            Some(Err(_)) => race_rejected += 1,
            None => race_cancelled += 1,
        }
    }
    // Re-activate todo for reload test and let any cancelled tasks settle.
    core.activate_plugin("todo");
    tokio::time::sleep(Duration::from_millis(30)).await;
    scenarios.push(ScenarioReport {
        name: "cancel_complete_generation_race",
        passed: true,
        duration_ms: t0.elapsed().as_secs_f64() * 1000.0,
        details: json!({
            "rounds": 20,
            "completed": race_completed,
            "rejected_stale": race_rejected,
            "cancelled_by_bump": race_cancelled,
            "total_rejected_handles": core.metrics.rejected_handles.load(Ordering::Relaxed),
        }),
    });

    // ── 6. Repeated disable / unload / reload leak check ─────────────────────
    let t0 = Instant::now();
    for _ in 0..5 {
        core.deactivate_plugin("echo");
        core.deactivate_plugin("todo");
        call_async_no_args(&probe, &locals, "unload_plugins")
            .await
            .map_err(|e| format!("unload_plugins failed: {e}"))?;
        core.activate_plugin("echo");
        core.activate_plugin("todo");
        call_async_no_args(&probe, &locals, "load_plugins")
            .await
            .map_err(|e| format!("reload load_plugins failed: {e}"))?;
    }
    core.deactivate_plugin("echo");
    core.deactivate_plugin("todo");
    call_async_no_args(&probe, &locals, "unload_plugins")
        .await
        .map_err(|e| format!("final unload_plugins failed: {e}"))?;
    tokio::time::sleep(Duration::from_millis(20)).await;

    let remaining_tasks: usize = {
        let res = call_async_no_args(&probe, &locals, "live_task_count")
            .await
            .map_err(|e| format!("live_task_count failed: {e}"))?;
        Python::attach(|py| res.extract::<usize>(py)).map_err(|e| e.to_string())?
    };
    // Only the task running `live_task_count` itself (1) may be active.
    if remaining_tasks > 1 {
        return Err(format!(
            "Leaked asyncio tasks after reload/unload: {remaining_tasks}"
        ));
    }
    if core.active_handle_count() != 0 {
        return Err(format!(
            "Leaked active Rust handles: {}",
            core.active_handle_count()
        ));
    }
    scenarios.push(ScenarioReport {
        name: "reload_and_clean_shutdown",
        passed: true,
        duration_ms: t0.elapsed().as_secs_f64() * 1000.0,
        details: json!({
            "reload_cycles": 5,
            "remaining_asyncio_tasks": remaining_tasks,
            "active_rust_handles": core.active_handle_count(),
        }),
    });

    // ── 7. Full Application lifecycle (boot, /api/health, restart, partial fail) ─
    let t0 = Instant::now();
    let app_raw: String = {
        let repo = args.repo_root.clone();
        let sup = args.supervisor_path.clone();
        let res = call_async(&probe, &locals, "check_full_application_lifecycle", |py| {
            Ok((repo, sup).into_pyobject(py)?.into_any().unbind())
        })
        .await
        .map_err(|e| format!("full_application_lifecycle failed: {e}"))?;
        Python::attach(|py| res.extract::<String>(py)).map_err(|e| e.to_string())?
    };
    tokio::time::sleep(Duration::from_millis(50)).await;
    let remaining_after_app: usize = {
        let res = call_async_no_args(&probe, &locals, "live_task_count")
            .await
            .map_err(|e| format!("live_task_count after app failed: {e}"))?;
        Python::attach(|py| res.extract::<usize>(py)).map_err(|e| e.to_string())?
    };
    if remaining_after_app > 1 {
        return Err(format!(
            "Leaked asyncio tasks after Application stop/restart/partial-fail: {remaining_after_app}"
        ));
    }
    let mut app_details: Value = serde_json::from_str(&app_raw).map_err(|e| e.to_string())?;
    app_details["remaining_asyncio_tasks"] = json!(remaining_after_app);
    scenarios.push(ScenarioReport {
        name: "full_application_lifecycle",
        passed: true,
        duration_ms: t0.elapsed().as_secs_f64() * 1000.0,
        details: app_details,
    });

    Ok(scenarios)
}

fn main() -> ExitCode {
    let total_start = Instant::now();
    let args = match parse_args() {
        Ok(a) => a,
        Err(e) => {
            eprintln!("{e}");
            return ExitCode::from(2);
        }
    };

    // 1. Register built-in PyO3 modules BEFORE initializing CPython.
    use host::{_nahida_embed_host, nahida_exec_native};
    pyo3::append_to_inittab!(_nahida_embed_host);
    pyo3::append_to_inittab!(nahida_exec_native);

    let core = HostCore::init_global();

    // 2. Configure the shared multi-threaded Tokio runtime.
    let mut builder = tokio::runtime::Builder::new_multi_thread();
    builder
        .worker_threads(2)
        .thread_name("nahida-m2b-tokio")
        .enable_all();
    pyo3_async_runtimes::tokio::init(builder);

    // 3. Initialize CPython once on the main thread.
    Python::initialize();
    let init_ms = total_start.elapsed().as_secs_f64() * 1000.0;

    // 4. Configure sys.executable, sys.path, load harness, and start main-thread asyncio loop.
    let setup = Python::attach(|py| -> PyResult<(Py<PyAny>, Py<PyAny>, TaskLocals)> {
        let sys = py.import("sys")?;
        sys.setattr("executable", &args.python_exe)?;
        let sys_path = sys.getattr("path")?;
        let path_list = sys_path.cast::<PyList>()?;

        // Insert repo paths and venv site-packages explicitly (no implicit CWD).
        let mut extra = vec![
            args.repo_root.clone(),
            format!("{}/nahida-bot-sdk", args.repo_root),
            format!("{}/plugins/echo", args.repo_root),
        ];
        extra.extend(args.site_packages.clone());
        for p in extra.into_iter().rev() {
            path_list.insert(0, p)?;
        }

        let code = CString::new(HARNESS_PY).expect("harness has no NUL bytes");
        let filename = CString::new("m2b_harness.py").unwrap();
        let mod_name = CString::new("m2b_harness").unwrap();
        let harness = PyModule::from_code(py, &code, &filename, &mod_name)?;
        let probe = harness.call_method0("get_probe")?.unbind();

        let asyncio = py.import("asyncio")?;
        let ev_loop = asyncio.call_method0("new_event_loop")?;
        asyncio.call_method1("set_event_loop", (&ev_loop,))?;
        let locals = TaskLocals::new(ev_loop.clone()).copy_context(py)?;
        Ok((probe, ev_loop.unbind(), locals))
    });

    let (probe, ev_loop, locals) = match setup {
        Ok(tuple) => tuple,
        Err(e) => {
            eprintln!("Embedded Python setup failed: {e}");
            return ExitCode::from(1);
        }
    };

    // 5. Spawn Tokio orchestrator; main thread runs asyncio loop until Tokio stops it.
    let stop_loop = Python::attach(|py| ev_loop.clone_ref(py));
    let drain_probe = Python::attach(|py| probe.clone_ref(py));
    let drain_locals = locals.clone();
    let driver = pyo3_async_runtimes::tokio::get_runtime().spawn(async move {
        let outcome = run_all_scenarios(core, probe, locals, args).await;
        let _ = call_async_no_args(&drain_probe, &drain_locals, "drain_remaining_tasks").await;
        let _ = Python::attach(|py| -> PyResult<()> {
            let bound = stop_loop.bind(py);
            let stop_fn = bound.getattr("stop")?;
            bound.call_method1("call_soon_threadsafe", (stop_fn,))?;
            Ok(())
        });
        outcome
    });

    let loop_res = Python::attach(|py| -> PyResult<()> {
        let bound = ev_loop.bind(py);
        let run_res = bound.call_method0("run_forever");
        let close_res = bound.call_method0("close");
        run_res?;
        close_res?;
        Ok(())
    });

    if let Err(e) = loop_res {
        driver.abort();
        eprintln!("Event loop exited abnormally: {e}");
        return ExitCode::from(1);
    }

    let outcome = pyo3_async_runtimes::tokio::get_runtime()
        .block_on(driver)
        .map_err(|e| format!("Tokio driver panicked: {e}"))
        .and_then(|inner| inner);

    let platform = if cfg!(windows) {
        "windows"
    } else if cfg!(target_os = "linux") {
        "linux"
    } else {
        "other"
    };

    match outcome {
        Ok(scenarios) => {
            let report = ProbeReport {
                ok: scenarios.iter().all(|s| s.passed),
                platform,
                init_ms: (init_ms * 100.0).round() / 100.0,
                total_ms: (total_start.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0,
                scenarios,
            };
            println!("{}", serde_json::to_string_pretty(&report).unwrap());
            if report.ok {
                ExitCode::SUCCESS
            } else {
                ExitCode::from(1)
            }
        }
        Err(err) => {
            eprintln!("M2b probe failed: {err}");
            ExitCode::from(1)
        }
    }
}
