//! Rust-owned core state and built-in PyO3 modules for the M2b embedding probe.
//!
//! Neither `HostCore` nor `nahida-exec-runner` stores Python objects. Built-in
//! modules (`_nahida_embed_host` and `nahida_exec_native`) are registered via
//! `append_to_inittab!` before `Python::initialize()`.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

use nahida_exec_runner::{Cancellation, Config, Job, Runner};
use pyo3::exceptions::{PyPermissionError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3_async_runtimes::tokio::{future_into_py, future_into_py_with_locals, get_runtime};
use serde_json::Value;
use tokio::sync::{Mutex as AsyncMutex, Semaphore};

static HOST_CORE: OnceLock<Arc<HostCore>> = OnceLock::new();

#[derive(Clone, Debug)]
struct HandleMeta {
    plugin_id: String,
    generation: u64,
    actor: String,
    active: bool,
}

#[derive(Default)]
pub struct HostMetrics {
    pub cas_attempts: AtomicU64,
    pub cas_applied: AtomicU64,
    pub rejected_handles: AtomicU64,
}

/// Core runtime state owned strictly by Rust.
pub struct HostCore {
    /// Deliberately constrained to 1 permit to verify that nested SDK callbacks
    /// (e.g. `todo_add` -> `plugin_data_compare_and_set`) never deadlock by
    /// contending for the outer tool concurrency slot.
    pub tool_slots: Arc<Semaphore>,
    next_handle: AtomicU64,
    generations: Mutex<HashMap<String, u64>>,
    handles: Mutex<HashMap<u64, HandleMeta>>,
    kv: AsyncMutex<HashMap<(String, String), Value>>,
    pub metrics: HostMetrics,
}

impl HostCore {
    pub fn init_global() -> Arc<Self> {
        HOST_CORE
            .get_or_init(|| {
                Arc::new(Self {
                    tool_slots: Arc::new(Semaphore::new(1)),
                    next_handle: AtomicU64::new(1),
                    generations: Mutex::default(),
                    handles: Mutex::default(),
                    kv: AsyncMutex::new(HashMap::new()),
                    metrics: HostMetrics::default(),
                })
            })
            .clone()
    }

    pub fn global() -> Result<Arc<Self>, &'static str> {
        HOST_CORE
            .get()
            .cloned()
            .ok_or("Embedded HostCore has not been initialized")
    }

    pub fn activate_plugin(&self, plugin_id: &str) -> u64 {
        let mut gens = self.generations.lock().unwrap();
        let entry = gens.entry(plugin_id.to_string()).or_insert(0);
        *entry += 1;
        *entry
    }

    pub fn deactivate_plugin(&self, plugin_id: &str) -> u64 {
        let next = self.activate_plugin(plugin_id);
        let mut handles = self.handles.lock().unwrap();
        for meta in handles.values_mut() {
            if meta.plugin_id == plugin_id && meta.generation < next {
                meta.active = false;
            }
        }
        next
    }

    pub fn issue_handle(&self, plugin_id: &str, actor: &str) -> Result<(u64, u64), &'static str> {
        let generation = *self
            .generations
            .lock()
            .unwrap()
            .get(plugin_id)
            .ok_or("Plugin is not active")?;
        let id = self.next_handle.fetch_add(1, Ordering::Relaxed);
        self.handles.lock().unwrap().insert(
            id,
            HandleMeta {
                plugin_id: plugin_id.to_string(),
                generation,
                actor: actor.to_string(),
                active: true,
            },
        );
        Ok((id, generation))
    }

    pub fn revoke_handle(&self, handle_id: u64) {
        if let Some(meta) = self.handles.lock().unwrap().get_mut(&handle_id) {
            meta.active = false;
        }
    }

    pub fn active_handle_count(&self) -> usize {
        self.handles
            .lock()
            .unwrap()
            .values()
            .filter(|m| m.active)
            .count()
    }

    pub async fn kv_len(&self, plugin_id: &str) -> usize {
        self.kv
            .lock()
            .await
            .keys()
            .filter(|(ns, _)| ns == plugin_id)
            .count()
    }

    fn authorize(&self, handle_id: u64) -> Result<HandleMeta, &'static str> {
        let meta = self
            .handles
            .lock()
            .unwrap()
            .get(&handle_id)
            .cloned()
            .ok_or("Unknown invocation handle")?;
        let current_gen = self
            .generations
            .lock()
            .unwrap()
            .get(&meta.plugin_id)
            .copied()
            .unwrap_or(0);
        if !meta.active || meta.generation != current_gen {
            self.metrics
                .rejected_handles
                .fetch_add(1, Ordering::Relaxed);
            return Err("Revoked or stale plugin generation handle");
        }
        Ok(meta)
    }

    pub async fn data_get(
        &self,
        handle_id: u64,
        key: String,
    ) -> Result<Option<Value>, &'static str> {
        let meta = self.authorize(handle_id)?;
        let store = self.kv.lock().await;
        Ok(store.get(&(meta.plugin_id, key)).cloned())
    }

    pub async fn data_list(
        &self,
        handle_id: u64,
        prefix: String,
    ) -> Result<HashMap<String, Value>, &'static str> {
        let meta = self.authorize(handle_id)?;
        let store = self.kv.lock().await;
        Ok(store
            .iter()
            .filter(|((ns, k), _)| ns == &meta.plugin_id && k.starts_with(&prefix))
            .map(|((_, k), v)| (k.clone(), v.clone()))
            .collect())
    }

    pub async fn data_compare_and_set(
        &self,
        handle_id: u64,
        key: String,
        expected: Option<Value>,
        new_value: Value,
    ) -> Result<bool, &'static str> {
        self.metrics.cas_attempts.fetch_add(1, Ordering::Relaxed);
        let meta = self.authorize(handle_id)?;
        let mut store = self.kv.lock().await;
        // Re-check authorization right before mutation in case revocation raced.
        self.authorize(handle_id)?;
        let compound = (meta.plugin_id, key);
        let current = store.get(&compound);
        let matched = match (&expected, current) {
            (None, None) => true,
            (Some(exp), Some(cur)) => exp == cur,
            _ => false,
        };
        if !matched {
            return Ok(false);
        }
        store.insert(compound, new_value);
        self.metrics.cas_applied.fetch_add(1, Ordering::Relaxed);
        Ok(true)
    }
}

// ── Built-in `_nahida_embed_host` module ─────────────────────────────────────

#[pyfunction]
fn data_get<'py>(py: Python<'py>, handle_id: u64, key: String) -> PyResult<Bound<'py, PyAny>> {
    let core = HostCore::global().map_err(PyRuntimeError::new_err)?;
    let locals = pyo3_async_runtimes::tokio::get_current_locals(py)?;
    future_into_py_with_locals(py, locals, async move {
        let value = core
            .data_get(handle_id, key)
            .await
            .map_err(PyPermissionError::new_err)?;
        match value {
            None => Ok(None),
            Some(v) => serde_json::to_string(&v)
                .map(Some)
                .map_err(|e| PyRuntimeError::new_err(e.to_string())),
        }
    })
}

#[pyfunction]
fn data_list<'py>(py: Python<'py>, handle_id: u64, prefix: String) -> PyResult<Bound<'py, PyAny>> {
    let core = HostCore::global().map_err(PyRuntimeError::new_err)?;
    let locals = pyo3_async_runtimes::tokio::get_current_locals(py)?;
    future_into_py_with_locals(py, locals, async move {
        let map = core
            .data_list(handle_id, prefix)
            .await
            .map_err(PyPermissionError::new_err)?;
        serde_json::to_string(&map).map_err(|e| PyRuntimeError::new_err(e.to_string()))
    })
}

#[pyfunction]
fn data_cas<'py>(
    py: Python<'py>,
    handle_id: u64,
    key: String,
    expected_json: Option<String>,
    new_json: String,
) -> PyResult<Bound<'py, PyAny>> {
    let core = HostCore::global().map_err(PyRuntimeError::new_err)?;
    let locals = pyo3_async_runtimes::tokio::get_current_locals(py)?;
    let (expected, new_value) = py
        .detach(|| -> Result<(Option<Value>, Value), String> {
            let exp = expected_json
                .map(|s| serde_json::from_str::<Value>(&s))
                .transpose()
                .map_err(|e| format!("Invalid expected JSON: {e}"))?;
            let new_val = serde_json::from_str::<Value>(&new_json)
                .map_err(|e| format!("Invalid value JSON: {e}"))?;
            Ok((exp, new_val))
        })
        .map_err(PyValueError::new_err)?;
    future_into_py_with_locals(py, locals, async move {
        core.data_compare_and_set(handle_id, key, expected, new_value)
            .await
            .map_err(PyPermissionError::new_err)
    })
}

#[pyfunction]
fn handle_actor(handle_id: u64) -> PyResult<String> {
    let core = HostCore::global().map_err(PyRuntimeError::new_err)?;
    let meta = core
        .authorize(handle_id)
        .map_err(PyPermissionError::new_err)?;
    Ok(meta.actor)
}

#[pymodule]
pub fn _nahida_embed_host(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("HOST_API_VERSION", 1)?;
    module.add_function(wrap_pyfunction!(data_get, module)?)?;
    module.add_function(wrap_pyfunction!(data_list, module)?)?;
    module.add_function(wrap_pyfunction!(data_cas, module)?)?;
    module.add_function(wrap_pyfunction!(handle_actor, module)?)?;
    Ok(())
}

// ── Built-in `nahida_exec_native` module (same contract as M2a wheel) ────────

#[pyclass(frozen, module = "nahida_exec_native")]
struct CancelHandle(Cancellation);

#[pymethods]
impl CancelHandle {
    #[getter]
    fn dispatched(&self) -> bool {
        self.0.dispatched()
    }

    fn cancel(&self) {
        self.0.cancel();
    }
}

#[pyclass(frozen, module = "nahida_exec_native")]
struct ExecRunner(Arc<Runner>);

#[pymethods]
impl ExecRunner {
    #[new]
    fn new(config: &str) -> PyResult<Self> {
        let policy: Config = serde_json::from_str(config)
            .map_err(|_| PyValueError::new_err("Invalid runner configuration"))?;
        Ok(Self(Arc::new(
            Runner::new(policy).map_err(PyValueError::new_err)?,
        )))
    }

    fn submit<'py>(
        &self,
        py: Python<'py>,
        payload: &str,
    ) -> PyResult<(CancelHandle, Bound<'py, PyAny>)> {
        let locals = pyo3_async_runtimes::tokio::get_current_locals(py)?;
        let submission = py
            .detach(|| {
                let job: Job =
                    serde_json::from_str(payload).map_err(|_| "Invalid execution request")?;
                let _enter = get_runtime().enter();
                self.0.submit(job)
            })
            .map_err(PyValueError::new_err)?;
        let cancel = CancelHandle(submission.cancel);
        let future = future_into_py_with_locals(py, locals, async move {
            let report = submission
                .result
                .await
                .map_err(|_| PyRuntimeError::new_err("Execution worker failed"))?;
            serde_json::to_string(&report)
                .map_err(|_| PyRuntimeError::new_err("Invalid execution report"))
        })?;
        Ok((cancel, future))
    }

    #[getter]
    fn snapshot(&self) -> PyResult<String> {
        serde_json::to_string(&self.0.snapshot())
            .map_err(|_| PyRuntimeError::new_err("Invalid execution snapshot"))
    }

    #[pyo3(signature = (requested=None))]
    fn tool_timeout(&self, requested: Option<f64>) -> PyResult<f64> {
        self.0
            .tool_timeout(requested)
            .map_err(PyValueError::new_err)
    }

    #[pyo3(signature = (requested=None))]
    fn tool_budget(&self, requested: Option<f64>) -> PyResult<f64> {
        self.0.tool_budget(requested).map_err(PyValueError::new_err)
    }

    fn close<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        self.0.close();
        let runner = self.0.clone();
        future_into_py(py, async move {
            runner.drained().await;
            Ok(())
        })
    }
}

#[pymodule]
pub fn nahida_exec_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("API_VERSION", 1)?;
    module.add("BUILTIN_EMBEDDED", true)?;
    module.add_class::<ExecRunner>()?;
    Ok(())
}
