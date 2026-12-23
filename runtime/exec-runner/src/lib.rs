//! Application-owned execution pool, independent of Python and the scheduler.
mod admission;
mod client;
mod state;

use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::{Duration, Instant};

use nahida_exec_supervisor::protocol::{Limits, Request};
use serde::Deserialize;
use tokio::task::JoinHandle;

pub use admission::{Cancellation, Snapshot};
pub use state::{Outcome, Proof, Report};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub supervisor: Vec<String>,
    pub limits: Limits,
    pub max_concurrency: usize,
    pub max_queued: usize,
    pub max_queued_per_owner: usize,
    pub startup_bytes: u64,
    pub queue_timeout_seconds: f64,
    pub default_timeout_seconds: f64,
    pub max_timeout_seconds: f64,
}

pub struct Runner(Arc<admission::Pool>);

fn duration(seconds: f64) -> Result<Duration, &'static str> {
    let value = Duration::try_from_secs_f64(seconds).map_err(|_| "Invalid deadline")?;
    if Instant::now().checked_add(value).is_none() {
        return Err("Deadline overflow");
    }
    Ok(value)
}

pub struct Submission {
    pub cancel: Cancellation,
    pub result: JoinHandle<Report>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Job {
    pub command: String,
    #[serde(deserialize_with = "Deserialize::deserialize")]
    pub cwd: Option<String>,
    #[serde(deserialize_with = "Deserialize::deserialize")]
    pub env: Option<BTreeMap<String, String>>,
    pub timeout: f64,
    pub remaining: Option<f64>,
    pub owner: String,
    pub service_class: String,
}

impl Runner {
    pub fn new(mut config: Config) -> Result<Self, &'static str> {
        if config.supervisor.first().is_none_or(String::is_empty)
            || config
                .max_concurrency
                .min(config.max_queued)
                .min(config.max_queued_per_owner)
                == 0
            || config.startup_bytes == 0
            || !(0.01..=1.0).contains(&config.limits.interval)
            || duration(config.queue_timeout_seconds)?.is_zero()
            || duration(config.default_timeout_seconds)?.is_zero()
            || config.default_timeout_seconds > config.max_timeout_seconds
            || duration(config.max_timeout_seconds)?.is_zero()
        {
            return Err("Invalid execution configuration");
        }
        config.startup_bytes = config.startup_bytes.min(config.limits.memory_bytes.get());
        Ok(Self(admission::Pool::new(config)))
    }

    pub fn snapshot(&self) -> Snapshot {
        self.0.snapshot()
    }

    pub fn close(&self) {
        self.0.close();
    }

    pub async fn drained(&self) {
        self.0.drained().await;
    }

    pub fn tool_timeout(&self, requested: Option<f64>) -> Result<f64, &'static str> {
        let config = &self.0.config;
        let value = requested.unwrap_or(config.default_timeout_seconds);
        if !value.is_finite() {
            return Err("timeout must be finite");
        }
        Ok(value.max(1.0).min(config.max_timeout_seconds))
    }

    pub fn tool_budget(&self, requested: Option<f64>) -> Result<f64, &'static str> {
        Ok(self.tool_timeout(requested)? + self.0.config.queue_timeout_seconds + 30.0)
    }

    /// Register synchronously so the queue is bounded before scheduling work.
    pub fn submit(&self, job: Job) -> Result<Submission, &'static str> {
        let since = Instant::now();
        let class = match job.service_class.as_str() {
            "interactive" => 0,
            "background" => 1,
            "maintenance" => 2,
            _ => return Err("Unknown execution service class"),
        };
        let cfg = &self.0.config;
        if duration(job.timeout)?.is_zero() {
            return Err("timeout must be positive and finite");
        }
        let parent = job.remaining.map(duration).transpose()?;
        let queue = duration(cfg.queue_timeout_seconds)?;
        let budget = parent.map_or(queue, |remaining| remaining.min(queue));
        let deadline = parent.map(|d| since + d);
        let req = Request {
            command: job.command,
            timeout: job.timeout,
            cwd: job.cwd,
            env: job.env,
            limits: cfg.limits.clone(),
        };
        let supervisor = cfg.supervisor.clone();
        let registered = if client::encode(&req).is_none() {
            Err("request_too_large")
        } else {
            self.0.register(job.owner, class)
        };
        let (cancel, mut ticket) = match registered {
            Ok(pair) => pair,
            Err(reason) => {
                let error = match reason {
                    "request_too_large" => "Execution request exceeds the 1 MiB supervisor budget",
                    "queue_full" => "Execution queue is full; try again later",
                    _ => "Execution pool is closed",
                };
                return Ok(Submission {
                    cancel: Cancellation::idle(),
                    result: tokio::spawn(async move { Report::local(reason, error) }),
                });
            }
        };
        let result = tokio::spawn(async move {
            let admitted = ticket.acquire(since, budget).await;
            let waited = since.elapsed();
            let mut report = match admitted {
                Err(reason) => Report::local(
                    reason,
                    match reason {
                        "execution_unavailable" => {
                            "All execution slots are isolated after cleanup failures"
                        }
                        "host_memory_pressure" => {
                            "Insufficient host memory within the queue budget"
                        }
                        "parent_disconnected" => "Cancelled while waiting for admission",
                        _ => "Execution did not start within its queue budget",
                    },
                ),
                Ok(()) if waited >= budget => {
                    Report::local("queue_timeout", "Execution queue budget expired")
                }
                Ok(()) => client::run(&mut ticket, &supervisor, req, deadline).await,
            };
            report.queue_wait_seconds = waited.as_secs_f64();
            ticket.finish(&report);
            report
        });
        Ok(Submission { cancel, result })
    }
}

impl Drop for Runner {
    fn drop(&mut self) {
        self.close();
    }
}
