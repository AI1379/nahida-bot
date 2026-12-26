//! M2a PyO3 extension entrypoint (`nahida_exec_native` wheel).

use pyo3::prelude::*;

#[pymodule]
fn nahida_exec_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    let mut builder = tokio::runtime::Builder::new_multi_thread();
    builder
        .worker_threads(2)
        .thread_name("nahida-exec")
        .enable_all();
    pyo3_async_runtimes::tokio::init(builder);
    nahida_py_exec_bridge::register_exec_native_module(module, false)
}
