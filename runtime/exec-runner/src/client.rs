//! One command, one independent supervisor, one request. The input pipe is
//! deliberately held open until the supervisor exits or cancellation wins.
use std::io;
use std::process::Stdio;
use std::time::{Duration, Instant};

use nahida_exec_supervisor::kill_descendants;
use nahida_exec_supervisor::protocol::{MAX_REQUEST_BYTES, Request};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};
use tokio::process::{Child, Command};
use tokio::time::timeout;

use crate::Report;
use crate::admission::Ticket;

const CLOSE: Duration = Duration::from_secs(8);
const REAP: Duration = Duration::from_secs(3);

pub(crate) fn encode(req: &Request) -> Option<Vec<u8>> {
    if req.command.len() > MAX_REQUEST_BYTES as usize {
        return None;
    }
    let mut wire = serde_json::to_vec(req).ok()?;
    wire.push(b'\n');
    (wire.len() < MAX_REQUEST_BYTES as usize).then_some(wire)
}

async fn read_pipe(pipe: impl AsyncRead + Unpin, budget: u64) -> io::Result<Vec<u8>> {
    let mut data = Vec::new();
    pipe.take(budget.saturating_add(1))
        .read_to_end(&mut data)
        .await?;
    if data.len() as u64 > budget {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Oversized supervisor reply",
        ));
    }
    Ok(data)
}

async fn force_close(child: &mut Child) {
    if matches!(child.try_wait(), Ok(None))
        && let Some(pid) = child.id()
    {
        kill_descendants(pid);
        let _ = child.start_kill();
    }
    let _ = timeout(REAP, child.wait()).await;
}

pub(crate) async fn run(
    ticket: &mut Ticket,
    argv: &[String],
    mut request: Request,
    deadline: Option<Instant>,
) -> Report {
    let mut command = Command::new(&argv[0]);
    command
        .args(&argv[1..])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    #[cfg(windows)]
    command.creation_flags(0x08000000);
    #[cfg(unix)]
    command.process_group(0);

    if *ticket.stop.borrow() {
        return Report::local("parent_disconnected", "Cancelled before spawn");
    }
    let mut actual = request.timeout;
    if let Some(parent) = deadline {
        let left = parent
            .saturating_duration_since(Instant::now())
            .as_secs_f64();
        actual = actual.min(left - (left * 0.1).min(15.0));
    }
    if actual <= 0.0 {
        return Report::local("queue_timeout", "Parent deadline expired before dispatch");
    }
    request.timeout = actual;
    let Some(wire) = encode(&request) else {
        return Report::local(
            "request_too_large",
            "Execution request exceeds the 1 MiB supervisor budget",
        );
    };
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(e) => return Report::local("supervisor_error", e.to_string()),
    };
    ticket.set_pid(child.id());
    let mut input = child.stdin.take().expect("piped input");
    let out = child.stdout.take().expect("piped output");
    let err = child.stderr.take().expect("piped diagnostics");
    let budget = (request.limits.output_bytes.get() as u64)
        .saturating_mul(12)
        .saturating_add(65536);
    if !ticket.begin_dispatch() {
        drop(input);
        let mut report = Report::local("parent_disconnected", "Cancelled before dispatch");
        if !matches!(timeout(CLOSE, child.wait()).await, Ok(Ok(_))) {
            force_close(&mut child).await;
            report.quarantine = true;
        }
        return report;
    }

    // Never retry a write, even if only part of the frame was accepted.
    // The same pinned read survives interruption of the write or the wait.
    let finished = {
        let exchange = async {
            tokio::try_join!(read_pipe(out, budget), read_pipe(err, budget), child.wait())
        };
        tokio::pin!(exchange);
        let send = async {
            input.write_all(&wire).await?;
            input.flush().await
        };
        let limit = tokio::time::sleep(Duration::from_secs_f64(actual) + Duration::from_secs(15));
        tokio::pin!(limit);
        // Drain both pipes even if the worker writes diagnostics while the
        // request is back-pressured. Neither pipe is restarted on EOF.
        let first = tokio::select! {
            biased;
            _ = ticket.stop.changed() => None,
            _ = &mut limit => None,
            result = &mut exchange => Some(result),
            written = send => match written {
                Err(error) => Some(Err(error)),
                Ok(()) => tokio::select! {
                    result = &mut exchange => Some(result),
                    _ = ticket.stop.changed() => None,
                    _ = &mut limit => None,
                }
            },
        };
        drop(input);
        match first {
            Some(result) => Some(result),
            None => timeout(CLOSE, exchange).await.ok(),
        }
    };
    let mut result = match finished {
        Some(Ok((raw, _, status))) if status.success() => Report::decode(&raw),
        Some(Ok((_, err, status))) => {
            let diagnostic = String::from_utf8_lossy(&err);
            Report::lost(if diagnostic.is_empty() {
                format!("Supervisor exited {status}")
            } else {
                diagnostic.into_owned()
            })
        }
        failure => {
            force_close(&mut child).await;
            Report::lost(
                failure
                    .and_then(Result::err)
                    .map_or_else(|| "Supervisor shutdown timed out".into(), |e| e.to_string()),
            )
        }
    };
    result.execution_timeout_seconds = Some(actual);
    result
}
