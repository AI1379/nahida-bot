//! Scalar transitions only. No Python object is retained while awaiting I/O.
use nahida_agent_core::{self as core, Action, Run};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;

#[pyclass(module = "nahida_exec_native")]
struct AgentRun(Run);

#[pymethods]
impl AgentRun {
    #[new]
    fn new(limit: usize, route_first: bool, model_retries: usize, tool_retries: usize) -> Self {
        Self(Run::new(limit, route_first).with_retries(model_retries, tool_retries))
    }

    fn retry_model(&mut self, attempt: usize) -> PyResult<bool> {
        self.0.retry_model(attempt).map_err(PyRuntimeError::new_err)
    }

    fn retry_tool(&mut self, step: usize, index: usize, attempt: usize) -> PyResult<bool> {
        self.0
            .retry_tool(step, index, attempt)
            .map_err(PyRuntimeError::new_err)
    }

    #[getter]
    fn step(&self) -> usize {
        self.0.step()
    }

    fn advance(&mut self, stop: bool) -> PyResult<&'static str> {
        Ok(
            match self.0.advance(stop).map_err(PyRuntimeError::new_err)? {
                Action::Route => "route",
                Action::Model => "model",
                Action::Tools => "tools",
                Action::Terminal(_) => "terminal",
            },
        )
    }

    fn replan(&mut self, handoff: bool) -> PyResult<()> {
        self.0.replan(handoff).map_err(PyRuntimeError::new_err)
    }

    fn respond(&mut self, ids: Vec<String>) -> PyResult<bool> {
        self.0.respond(ids).map_err(|error| match error {
            core::DUPLICATE_CALL_ID => PyValueError::new_err(error),
            _ => PyRuntimeError::new_err(error),
        })
    }

    fn interrupt(&mut self, provider_error: bool) -> PyResult<()> {
        self.0
            .interrupt(provider_error)
            .map_err(PyRuntimeError::new_err)
    }

    fn terminal(&self) -> PyResult<(&'static str, &'static str)> {
        Ok(self
            .0
            .terminal()
            .map_err(PyRuntimeError::new_err)?
            .verdict())
    }

    fn plan(
        &mut self,
        step: usize,
        ids: Vec<String>,
        safe: Vec<bool>,
        limit: usize,
    ) -> PyResult<()> {
        self.0
            .batch(step)
            .and_then(|batch| batch.plan(&ids, safe, limit))
            .map_err(PyRuntimeError::new_err)
    }

    fn segment(&mut self, step: usize, stop: bool) -> PyResult<Option<(usize, usize, usize)>> {
        self.0
            .batch(step)
            .and_then(|batch| batch.segment(stop))
            .map_err(PyRuntimeError::new_err)
    }

    fn receipt(&mut self, step: usize, index: usize, id: &str) -> PyResult<()> {
        self.0
            .batch(step)
            .and_then(|batch| batch.receipt(index, id))
            .map_err(PyRuntimeError::new_err)
    }

    fn cancelled_receipt(&mut self, step: usize, index: usize, id: &str) -> PyResult<()> {
        self.0
            .batch(step)
            .and_then(|batch| batch.cancelled_receipt(index, id))
            .map_err(PyRuntimeError::new_err)
    }

    fn accept(&mut self, step: usize, ids: Vec<String>) -> PyResult<()> {
        self.0.accept(step, &ids).map_err(PyRuntimeError::new_err)
    }

    #[getter]
    fn attempts(&self) -> usize {
        self.0.compaction.attempts()
    }

    #[getter]
    fn stopped(&self) -> &'static str {
        self.0.compaction.stopped()
    }

    fn summary_failed(&mut self) {
        self.0.compaction.failed();
    }

    fn begin_compaction(&mut self, limit: usize, cooldown: usize) -> bool {
        self.0.compaction.begin(self.0.step(), limit, cooldown)
    }

    fn evaluate_compaction(
        &mut self,
        before: usize,
        after: usize,
        tool_tokens: usize,
        soft_limit: usize,
        min_savings: f64,
    ) -> bool {
        self.0
            .compaction
            .evaluate(before, after, tool_tokens, soft_limit, min_savings)
    }
}

#[pyclass(module = "nahida_exec_native")]
struct BackgroundQueue(core::BackgroundQueue);

#[pymethods]
impl BackgroundQueue {
    #[new]
    fn new(limit: usize) -> PyResult<Self> {
        core::BackgroundQueue::new(limit)
            .map(Self)
            .map_err(PyRuntimeError::new_err)
    }

    fn submit(&mut self, id: String) -> PyResult<bool> {
        self.0.submit(id).map_err(PyRuntimeError::new_err)
    }

    fn release(&mut self, id: &str) -> PyResult<Option<String>> {
        self.0.release(id).map_err(PyRuntimeError::new_err)
    }

    fn status(&self, terminal: &str, has_text: bool) -> &'static str {
        core::child_status(terminal, has_text)
    }
}

#[pyclass(module = "nahida_exec_native")]
struct ClaimPlan(Option<core::ClaimPlan>);

#[pymethods]
impl ClaimPlan {
    #[new]
    fn new(now: String, available: usize, excluded: Vec<String>) -> Self {
        Self(Some(core::ClaimPlan::new(now, available, excluded)))
    }

    #[getter]
    fn scan_limit(&self) -> usize {
        self.0.as_ref().map_or(0, core::ClaimPlan::scan_limit)
    }

    fn select(&mut self, rows: Vec<(String, String)>) -> PyResult<Vec<usize>> {
        let plan = self
            .0
            .take()
            .ok_or_else(|| PyRuntimeError::new_err("claim already consumed"))?;
        Ok(plan.select(rows))
    }
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("AGENT_API_VERSION", 2)?;
    module.add_class::<AgentRun>()?;
    module.add_class::<BackgroundQueue>()?;
    module.add_class::<ClaimPlan>()
}
