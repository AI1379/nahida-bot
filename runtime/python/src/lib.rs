//! Internal PyO3 bindings for the application-owned execution pool.
use std::sync::Arc;

use nahida_exec_runner::{Cancellation, Config, Job, Runner};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3_async_runtimes::tokio::{future_into_py, get_runtime};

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
        // The owned Rust task is independent of the observer Future. Python
        // requests cancellation via the handle and still receives a receipt.
        let future =
            pyo3_async_runtimes::tokio::future_into_py_with_locals(py, locals, async move {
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
fn nahida_exec_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    let mut builder = tokio::runtime::Builder::new_multi_thread();
    builder
        .worker_threads(2)
        .thread_name("nahida-exec")
        .enable_all();
    pyo3_async_runtimes::tokio::init(builder);
    module.add("API_VERSION", 1)?;
    module.add_class::<ExecRunner>()?;
    Ok(())
}
