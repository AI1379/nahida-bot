//! Built-in PyO3 module registration and CPython environment bootstrap.

use pyo3::prelude::*;
use pyo3::types::PyList;

use crate::cli::ResolvedBootstrap;

/// Built-in `nahida_exec_native` module registered via `append_to_inittab!`
/// BEFORE `Python::initialize()` so Python never loads a duplicate disk wheel.
#[pymodule]
pub fn nahida_exec_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    nahida_py_exec_bridge::register_exec_native_module(module, true)
}

/// Configure `sys.executable` and `sys.path` explicitly (no implicit CWD) and
/// verify that `nahida_exec_native` resolves to our built-in module.
pub fn configure_python_env(py: Python<'_>, bootstrap: &ResolvedBootstrap) -> PyResult<()> {
    let sys = py.import("sys")?;

    if let Some(ref py_exe) = bootstrap.python_exe {
        sys.setattr("executable", py_exe.to_string_lossy().as_ref())?;
    }

    let sys_path = sys.getattr("path")?;
    let path_list = sys_path.cast::<PyList>()?;
    let existing: Vec<String> = path_list
        .iter()
        .filter_map(|item| item.extract::<String>().ok())
        .collect();

    let mut to_prepend: Vec<String> = Vec::new();
    if let Some(ref root) = bootstrap.repo_root {
        let root_str = root.to_string_lossy().to_string();
        if !existing.contains(&root_str) {
            to_prepend.push(root_str);
        }
        let sdk = root.join("nahida-bot-sdk");
        if sdk.is_dir() {
            let sdk_str = sdk.to_string_lossy().to_string();
            if !existing.contains(&sdk_str) && !to_prepend.contains(&sdk_str) {
                to_prepend.push(sdk_str);
            }
        }
    }
    for sp in &bootstrap.site_packages {
        let sp_str = sp.to_string_lossy().to_string();
        if !existing.contains(&sp_str) && !to_prepend.contains(&sp_str) {
            to_prepend.push(sp_str);
        }
    }
    for entry in to_prepend.into_iter().rev() {
        path_list.insert(0, entry)?;
    }

    // Verify early that importing `nahida_exec_native` yields our built-in module
    // rather than an external `.pyd`/`.so` wheel on `sys.path`.
    let native = py.import("nahida_exec_native")?;
    let has_file = native
        .getattr("__file__")
        .ok()
        .is_some_and(|v| !v.is_none());
    let embedded = native
        .getattr("BUILTIN_EMBEDDED")
        .and_then(|v| v.extract::<bool>())
        .unwrap_or(false);
    let api_version = native
        .getattr("API_VERSION")
        .and_then(|v| v.extract::<u32>())
        .unwrap_or(0);
    if has_file || !embedded || api_version != nahida_py_exec_bridge::API_VERSION {
        return Err(pyo3::exceptions::PyRuntimeError::new_err(format!(
            "nahida_exec_native verification failed (has_file={has_file}, embedded={embedded}, api_version={api_version})"
        )));
    }
    Ok(())
}
