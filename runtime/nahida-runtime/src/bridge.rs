//! Cross-thread Tokio <-> main-thread asyncio bridge with RAII cancellation.

use std::sync::atomic::{AtomicU64, Ordering};

use pyo3::prelude::*;
use pyo3::types::PyTuple;
use pyo3_async_runtimes::TaskLocals;

static NEXT_INVOCATION_ID: AtomicU64 = AtomicU64::new(1);

/// RAII guard that propagates Rust future cancellation (drop) to the tracked
/// Python `asyncio.Task` on the main event loop.
///
/// Dropping a `pyo3_async_runtimes::into_future_with_locals` future alone does
/// NOT cancel the underlying Python task.
struct PyCancelGuard {
    host: Py<PyAny>,
    event_loop: Py<PyAny>,
    inv_id: u64,
    completed: bool,
}

impl PyCancelGuard {
    fn cancel(&self) -> PyResult<()> {
        Python::attach(|py| {
            let cancel_fn = self.host.bind(py).getattr("cancel_tracked")?;
            let ev_loop = self.event_loop.bind(py);
            // into_future_with_locals queues ensure_future first. Give the task
            // one loop turn to register its id even if cancellation is immediate.
            ev_loop.call_method1(
                "call_soon_threadsafe",
                (ev_loop.getattr("call_soon")?, cancel_fn, self.inv_id),
            )?;
            Ok(())
        })
    }
}

impl Drop for PyCancelGuard {
    fn drop(&mut self) {
        if !self.completed {
            let _ = self.cancel();
        }
    }
}

/// Invoke an async method on `EmbeddedHost` from a Tokio task onto the main
/// thread's `asyncio` loop, propagating Rust drop/cancellation cleanly.
pub async fn call_async(
    host: &Py<PyAny>,
    locals: &TaskLocals,
    method: &str,
    build_args: impl FnOnce(Python<'_>) -> PyResult<Py<PyAny>>,
) -> PyResult<Py<PyAny>> {
    call_interruptible(host, locals, method, build_args, std::future::pending()).await
}

/// Request cancellation but await Python's finally blocks before starting teardown.
pub async fn call_interruptible(
    host: &Py<PyAny>,
    locals: &TaskLocals,
    method: &str,
    build_args: impl FnOnce(Python<'_>) -> PyResult<Py<PyAny>>,
    interrupt: impl Future<Output = ()>,
) -> PyResult<Py<PyAny>> {
    let inv_id = NEXT_INVOCATION_ID.fetch_add(1, Ordering::Relaxed);
    let (future, mut guard) = Python::attach(|py| -> PyResult<_> {
        let args = build_args(py)?;
        let coro = host.bind(py).call_method1(
            "run_tracked",
            (inv_id, method, args.bind(py).cast::<PyTuple>()?),
        )?;
        let fut = pyo3_async_runtimes::into_future_with_locals(locals, coro)?;
        let guard = PyCancelGuard {
            host: host.clone_ref(py),
            event_loop: locals.event_loop(py).unbind(),
            inv_id,
            completed: false,
        };
        Ok((fut, guard))
    })?;
    tokio::pin!(future);
    let res = tokio::select! {
        res = &mut future => res,
        _ = interrupt => {
            if let Err(err) = guard.cancel() {
                eprintln!("Failed to cancel {method}: {err}");
            }
            future.await
        }
    };
    guard.completed = true;
    res
}

pub async fn call_async_no_args(
    host: &Py<PyAny>,
    locals: &TaskLocals,
    method: &str,
) -> PyResult<Py<PyAny>> {
    call_async(host, locals, method, |py| {
        Ok(PyTuple::empty(py).into_any().unbind())
    })
    .await
}

/// Schedule a synchronous zero-or-one-arg callback onto the main event loop
/// thread (safe to call from Tokio signal handlers without racing `asyncio`).
pub fn schedule_on_loop(
    host: &Py<PyAny>,
    locals: &TaskLocals,
    method: &str,
    arg: Option<&str>,
) -> PyResult<()> {
    Python::attach(|py| {
        let callback = host.bind(py).getattr(method)?;
        let ev_loop = locals.event_loop(py);
        match arg {
            Some(value) => {
                ev_loop.call_method1("call_soon_threadsafe", (callback, value))?;
            }
            None => {
                ev_loop.call_method1("call_soon_threadsafe", (callback,))?;
            }
        }
        Ok(())
    })
}
