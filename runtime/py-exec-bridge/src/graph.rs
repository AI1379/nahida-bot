//! PyO3 binding for the M4.2 task graph. Every argument and result is a typed
//! primitive (no encoded JSON); the graph only records state, the Python
//! orchestrator performs cancellation and persistence.

use nahida_session_core::graph::{Error, Status, TaskGraph as CoreGraph};
use pyo3::exceptions::{PyPermissionError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyDict;

#[pyclass(module = "nahida_exec_native")]
pub struct TaskGraph(CoreGraph);

fn error(err: Error) -> PyErr {
    if err == Error::Forbidden {
        PyPermissionError::new_err(err.message())
    } else {
        PyValueError::new_err(err.message())
    }
}

#[pymethods]
impl TaskGraph {
    #[new]
    fn new() -> Self {
        Self(CoreGraph::new())
    }

    #[pyo3(signature = (task_id, requester_session_id, session_id, parent_task_id=None, attached=false))]
    fn register(
        &mut self,
        task_id: &str,
        requester_session_id: &str,
        session_id: &str,
        parent_task_id: Option<&str>,
        attached: bool,
    ) -> PyResult<()> {
        self.0
            .register(
                task_id,
                requester_session_id,
                session_id,
                parent_task_id,
                attached,
            )
            .map_err(error)
    }

    fn start(&mut self, task_id: &str) -> PyResult<bool> {
        self.0.start(task_id).map_err(error)
    }

    fn finish(&mut self, task_id: &str, status: &str) -> PyResult<(String, Vec<String>)> {
        let parsed = Status::parse(status).map_err(error)?;
        let settled = self.0.finish(task_id, parsed).map_err(error)?;
        Ok((settled.status.as_str().to_owned(), settled.cancelled))
    }

    #[pyo3(signature = (observer, target, requester_session_id))]
    fn wait(
        &mut self,
        observer: Option<&str>,
        target: &str,
        requester_session_id: &str,
    ) -> PyResult<String> {
        self.0
            .wait(observer, target, requester_session_id)
            .map(|status| status.as_str().to_owned())
            .map_err(error)
    }

    fn release_wait(&mut self, observer: &str, target: &str) {
        self.0.release_wait(observer, target);
    }

    fn stop(
        &mut self,
        task_id: &str,
        requester_session_id: &str,
    ) -> PyResult<(String, Vec<String>)> {
        let settled = self.0.stop(task_id, requester_session_id).map_err(error)?;
        Ok((settled.status.as_str().to_owned(), settled.cancelled))
    }

    fn get<'py>(&self, py: Python<'py>, task_id: &str) -> PyResult<Option<Bound<'py, PyDict>>> {
        let Some(info) = self.0.get(task_id) else {
            return Ok(None);
        };
        let dict = PyDict::new(py);
        dict.set_item("task_id", info.task_id)?;
        dict.set_item("requester_session_id", info.requester_session_id)?;
        dict.set_item("session_id", info.session_id)?;
        dict.set_item("parent_task_id", info.parent_task_id)?;
        dict.set_item("attached", info.attached)?;
        dict.set_item("status", info.status.as_str())?;
        dict.set_item("waiting_for", info.waiting_for)?;
        Ok(Some(dict))
    }
}

/// Add the no-argument `TaskGraph` class to `nahida_exec_native`.
pub(super) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<TaskGraph>()?;
    Ok(())
}
