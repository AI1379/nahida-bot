//! Short transitions only. Python keeps handlers, futures and call frames.
//! There is deliberately no constructor for PluginLease or PluginCall.

use nahida_plugin_core::{Call, Catalog, Declaration, Error, Lease, MAX_BATCH, MAX_CAPABILITIES};
use pyo3::exceptions::{
    PyBlockingIOError, PyOverflowError, PyPermissionError, PyRuntimeError, PyValueError,
};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyInt, PyList, PyTuple};

pyo3::create_exception!(nahida_exec_native, PluginStaleError, PyPermissionError);
pyo3::create_exception!(nahida_exec_native, PluginConflictError, PyRuntimeError);
pyo3::create_exception!(nahida_exec_native, PluginDeniedError, PyPermissionError);

fn error(reason: Error) -> PyErr {
    let message = reason.message();
    match reason {
        Error::Stale => PluginStaleError::new_err(message),
        Error::Forbidden => PluginDeniedError::new_err(message),
        Error::Version | Error::Conflict | Error::Draining => PluginConflictError::new_err(message),
        Error::Invalid => PyValueError::new_err(message),
        Error::Capacity => PyBlockingIOError::new_err(message),
        Error::Exhausted => PyOverflowError::new_err(message),
    }
}

fn declaration(row: Bound<'_, PyAny>) -> PyResult<Declaration> {
    let fields = row.cast::<PyTuple>().map_err(|_| error(Error::Invalid))?;
    if fields.len() != 4 {
        return Err(error(Error::Invalid));
    }
    let handler = fields.get_item(2)?;
    let digest = fields.get_item(3)?;
    let digest = digest
        .cast::<PyBytes>()
        .map_err(|_| error(Error::Invalid))?;
    let handler = handler
        .cast_exact::<PyInt>()
        .map_err(|_| error(Error::Invalid))?;
    Ok((
        fields.get_item(0)?.extract()?,
        fields.get_item(1)?.extract()?,
        handler.extract()?,
        digest
            .as_bytes()
            .try_into()
            .map_err(|_| error(Error::Invalid))?,
    ))
}

#[pyclass(frozen, module = "nahida_exec_native")]
struct PluginLease(Lease);

#[pymethods]
impl PluginLease {
    #[getter]
    fn owner(&self) -> &str {
        self.0.owner()
    }

    #[getter]
    fn version(&self) -> &str {
        self.0.version()
    }

    #[getter]
    fn generation(&self) -> u64 {
        self.0.generation()
    }
}

#[pyclass(frozen, module = "nahida_exec_native")]
struct PluginCall(Call);

#[pyclass(module = "nahida_exec_native")]
struct PluginCatalog(Catalog);

#[pymethods]
impl PluginCatalog {
    #[new]
    fn new() -> Self {
        Self(Catalog::default())
    }

    #[getter]
    fn version(&self) -> u64 {
        self.0.version()
    }

    #[getter]
    fn snapshot<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let stats = self.0.snapshot();
        let result = PyDict::new(py);
        result.set_item("version", stats.version)?;
        result.set_item("active", stats.active)?;
        result.set_item("preparing", stats.preparing)?;
        result.set_item("entries", stats.entries)?;
        result.set_item("calls", stats.calls)?;
        Ok(result)
    }

    fn prepare(
        slf: &Bound<'_, Self>,
        owner: &str,
        version: &str,
        capabilities: &Bound<'_, PyList>,
    ) -> PyResult<PluginLease> {
        if capabilities.len() > MAX_CAPABILITIES {
            return Err(error(Error::Capacity));
        }
        // Python conversion may run user code, including catalog reads.
        let capabilities = capabilities.extract()?;
        slf.try_borrow_mut()?
            .0
            .prepare(owner, version, capabilities)
            .map(PluginLease)
            .map_err(error)
    }

    fn publish(
        slf: &Bound<'_, Self>,
        lease: &PluginLease,
        expected_version: u64,
        entries: &Bound<'_, PyList>,
    ) -> PyResult<u64> {
        if entries.len() > MAX_BATCH {
            return Err(error(Error::Capacity));
        }
        let batch = entries.iter().map(declaration).collect::<PyResult<_>>()?;
        slf.try_borrow_mut()?
            .0
            .publish(&lease.0, expected_version, batch)
            .map_err(error)
    }

    fn validate_replacement(
        slf: &Bound<'_, Self>,
        lease: &PluginLease,
        entries: &Bound<'_, PyList>,
    ) -> PyResult<()> {
        if entries.len() > MAX_BATCH {
            return Err(error(Error::Capacity));
        }
        let batch = entries.iter().map(declaration).collect::<PyResult<_>>()?;
        slf.try_borrow()?
            .0
            .validate_replacement(&lease.0, batch)
            .map_err(error)
    }

    fn lookup(&self, kind: &str, name: &str) -> PyResult<Option<(String, u64, u64)>> {
        self.0.lookup(kind, name).map_err(error)
    }

    fn entries(&self, kind: &str) -> PyResult<Vec<(String, String, u64, u64)>> {
        self.0.entries(kind).map_err(error)
    }

    fn active(&self, lease: &PluginLease) -> bool {
        self.0.active(&lease.0)
    }

    fn revoke(&mut self, lease: &PluginLease) -> bool {
        self.0.revoke(&lease.0)
    }

    fn check_preparing(&self, lease: &PluginLease, capability: &str) -> PyResult<()> {
        self.0.check_preparing(&lease.0, capability).map_err(error)
    }

    fn open_call(
        &mut self,
        lease: &PluginLease,
        handler_ref: u64,
        actor: &str,
        revision: u64,
    ) -> PyResult<PluginCall> {
        self.0
            .open_call(&lease.0, handler_ref, actor, revision)
            .map(PluginCall)
            .map_err(error)
    }

    #[pyo3(signature = (lease, capability, call=None))]
    fn check(
        &self,
        lease: &PluginLease,
        capability: &str,
        call: Option<&PluginCall>,
    ) -> PyResult<()> {
        self.0
            .check(&lease.0, capability, call.map(|c| &c.0))
            .map_err(error)
    }

    fn check_call(&self, call: &PluginCall) -> PyResult<()> {
        self.0.check_call(&call.0).map_err(error)
    }

    fn check_context(&self, call: &PluginCall, actor: &str, revision: u64) -> PyResult<()> {
        self.0
            .check_context(&call.0, actor, revision)
            .map_err(error)
    }

    fn cancel_call(&mut self, call: &PluginCall) -> bool {
        self.0.cancel_call(&call.0)
    }

    fn close_call(&mut self, call: &PluginCall) -> bool {
        self.0.close_call(&call.0)
    }
}

pub(super) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("PLUGIN_API_VERSION", 1)?;
    module.add(
        "PluginStaleError",
        module.py().get_type::<PluginStaleError>(),
    )?;
    module.add(
        "PluginDeniedError",
        module.py().get_type::<PluginDeniedError>(),
    )?;
    module.add(
        "PluginConflictError",
        module.py().get_type::<PluginConflictError>(),
    )?;
    module.add_class::<PluginLease>()?;
    module.add_class::<PluginCall>()?;
    module.add_class::<PluginCatalog>()
}
