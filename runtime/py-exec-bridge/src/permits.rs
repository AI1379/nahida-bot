//! Short, synchronous state transitions only; no borrow spans a Python await.
use nahida_session_core::permits::{Denied, Handle, Operation, PermitPool as Pool, Scope};
use pyo3::exceptions::{PyBlockingIOError, PyPermissionError, PyValueError};
use pyo3::prelude::*;

type Policy = (Option<Vec<String>>, Vec<String>);
type Facts = (
    Option<String>,
    bool,
    String,
    [u8; 32],
    [u8; 32],
    u64,
    String,
    u64,
);

fn operation(
    (actor, requires_identity, tool, target, arguments, revision, plugin, generation): Facts,
) -> Operation {
    Operation {
        actor,
        requires_identity,
        tool,
        target,
        arguments,
        revision,
        plugin,
        generation,
    }
}

fn denied(reason: Denied) -> PyErr {
    match reason {
        Denied::Invalid => PyValueError::new_err("Invalid invocation facts or capacity"),
        Denied::Capacity => PyBlockingIOError::new_err("Invocation ledger full"),
        Denied::Unauthorized => PyPermissionError::new_err("Operation not authorized"),
        Denied::Stale => PyPermissionError::new_err("Stale invocation or receipt"),
    }
}

#[pyclass(frozen, module = "nahida_exec_native")]
struct Permit(Handle);

#[pymethods]
impl Permit {
    #[getter]
    fn epoch(&self) -> u64 {
        self.0.epoch()
    }
}

#[pyclass(module = "nahida_exec_native")]
struct PermitPool(Pool);

#[pymethods]
impl PermitPool {
    #[new]
    fn new(max_in_flight: usize) -> PyResult<Self> {
        Pool::new(max_in_flight).map(Self).map_err(denied)
    }

    #[getter]
    fn snapshot(&self) -> (usize, usize, usize) {
        self.0.snapshot()
    }

    fn issue(&mut self, facts: Facts, parent: Policy) -> PyResult<Permit> {
        let (allow, deny) = parent;
        self.0
            .issue(operation(facts), &Scope { allow, deny })
            .map(Permit)
            .map_err(denied)
    }

    fn revoke(&mut self, permit: &Permit) -> PyResult<()> {
        self.0.revoke(&permit.0).map_err(denied)
    }

    fn consume(&mut self, permit: &Permit, facts: Facts, current: Policy) -> PyResult<()> {
        let (allow, deny) = current;
        self.0
            .consume(&permit.0, &operation(facts), &Scope { allow, deny })
            .map_err(denied)
    }

    fn release(&mut self, permit: &Permit) -> PyResult<()> {
        self.0.release(&permit.0).map_err(denied)
    }

    fn quarantine(&mut self, permit: &Permit) -> PyResult<()> {
        self.0.quarantine(&permit.0).map_err(denied)
    }

    fn confirm(&mut self, permit: &Permit, epoch: u64, generation: u64) -> PyResult<()> {
        self.0.confirm(&permit.0, epoch, generation).map_err(denied)
    }
}

pub(super) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<PermitPool>()
}
