//! Process-wide signal ownership and a hard deadline independent of Python's GIL.

use std::io::{self, Write};
use std::sync::Once;
use std::time::Duration;

use tokio::sync::mpsc;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ShutdownSignal {
    Interrupt,
    Terminate,
}

impl ShutdownSignal {
    pub fn as_python_name(self) -> &'static str {
        match self {
            Self::Interrupt => "SIGINT",
            Self::Terminate => "SIGTERM",
        }
    }
}

/// The binary runs exactly one application. Neither repeated signals nor the
/// transition from startup to cleanup may extend the first shutdown deadline.
pub fn arm_deadline(timeout: Duration) {
    static ARMED: Once = Once::new();
    ARMED.call_once(|| {
        // Even scheduling a callback or dropping a PyCancelGuard can block on
        // the GIL. Do not rely on the driver or asyncio to enforce this limit.
        let watchdog = std::thread::Builder::new().spawn(move || {
            std::thread::sleep(timeout);
            let _ = writeln!(
                io::stderr(),
                "Application shutdown exceeded {timeout:?} timeout; forcing exit."
            );
            std::process::exit(super::EXIT_ERROR.into());
        });
        if let Err(err) = watchdog {
            let _ = writeln!(io::stderr(), "Failed to arm shutdown deadline: {err}");
            std::process::exit(super::EXIT_ERROR.into());
        }
    });
}

/// Register synchronously, not on the first poll of a spawned ctrl_c future.
pub fn listen(timeout: Duration) -> io::Result<mpsc::Receiver<ShutdownSignal>> {
    let rt = pyo3_async_runtimes::tokio::get_runtime();
    let _entered = rt.enter();
    #[cfg(unix)]
    let (mut interrupt, mut terminate) = {
        use tokio::signal::unix::{SignalKind, signal};
        (
            signal(SignalKind::interrupt())?,
            signal(SignalKind::terminate())?,
        )
    };
    #[cfg(windows)]
    let (mut interrupt, mut break_event, mut close, mut shutdown) = {
        use tokio::signal::windows;
        (
            windows::ctrl_c()?,
            windows::ctrl_break()?,
            windows::ctrl_close()?,
            windows::ctrl_shutdown()?,
        )
    };

    let (tx, rx) = mpsc::channel(2);
    rt.spawn(async move {
        loop {
            #[cfg(unix)]
            let sig = tokio::select! {
                _ = interrupt.recv() => ShutdownSignal::Interrupt,
                _ = terminate.recv() => ShutdownSignal::Terminate,
            };
            #[cfg(windows)]
            let sig = tokio::select! {
                _ = interrupt.recv() => ShutdownSignal::Interrupt,
                _ = break_event.recv() => ShutdownSignal::Interrupt,
                _ = close.recv() => ShutdownSignal::Terminate,
                _ = shutdown.recv() => ShutdownSignal::Terminate,
            };
            arm_deadline(timeout);
            if tx.send(sig).await.is_err() {
                break;
            }
        }
    });
    Ok(rx)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn first_deadline_forces_nonzero_exit_without_a_runtime() {
        // Exercise process::exit in a disposable copy of the test executable.
        const CHILD: &str = "NAHIDA_TEST_SHUTDOWN_DEADLINE_CHILD";
        if std::env::var_os(CHILD).is_some() {
            arm_deadline(Duration::from_millis(100));
            arm_deadline(Duration::from_millis(1));
            std::thread::sleep(Duration::from_secs(3));
            panic!("watchdog failed to exit");
        }
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .env(CHILD, "1")
            .args([
                "--exact",
                "signals::tests::first_deadline_forces_nonzero_exit_without_a_runtime",
            ])
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(crate::EXIT_ERROR.into()));
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains("shutdown exceeded 100ms"), "{stderr}");
    }
}
