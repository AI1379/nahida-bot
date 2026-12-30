//! Single-owner decisions. Network, asyncio and database transactions stay in the host.
mod batch;
mod budget;
mod jobs;

use std::collections::HashSet;

pub use batch::Batch;
pub use budget::Compaction;
pub use jobs::{BackgroundQueue, ClaimPlan, child_status};

type Result<T> = std::result::Result<T, &'static str>;
pub const DUPLICATE_CALL_ID: &str = "duplicate_tool_call_id";

#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub enum Terminal {
    NoTools,
    ToolsCompleted,
    Exhausted,
    Cancelled,
    ProviderError,
}

impl Terminal {
    pub fn verdict(self) -> (&'static str, &'static str) {
        match self {
            Self::NoTools => ("completed", "no_tool_calls"),
            Self::ToolsCompleted => ("completed", "tool_calls_completed"),
            Self::Exhausted => ("incomplete", "max_steps_reached"),
            Self::Cancelled => ("cancelled", "cancelled"),
            Self::ProviderError => ("failed", "provider_error"),
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum Action {
    Route,
    Model,
    Tools,
    Terminal(Terminal),
}

enum Phase {
    Ready,
    Deciding { routing: bool, retries: usize },
    Tools { batch: Batch, started: bool },
    Finished(Terminal),
}

/// One instance per run, including all resumptions. A driver can only submit
/// the result of the outstanding action, never ask for another model in flight.
pub struct Run {
    phase: Phase,
    step: usize,
    limit: usize,
    route_first: bool,
    completed_calls: HashSet<String>,
    cancelled: bool,
    model_retries: usize,
    tool_retries: usize,
    pub compaction: Compaction,
}

impl Run {
    pub fn new(limit: usize, route_first: bool) -> Self {
        Self {
            phase: Phase::Ready,
            step: 0,
            limit,
            route_first,
            completed_calls: HashSet::new(),
            cancelled: false,
            model_retries: 0,
            tool_retries: 0,
            compaction: Compaction::default(),
        }
    }

    pub fn with_retries(mut self, model: usize, tool: usize) -> Self {
        self.model_retries = model;
        self.tool_retries = tool;
        self
    }

    pub fn retry_model(&mut self, attempt: usize) -> Result<bool> {
        let Phase::Deciding {
            ref mut retries, ..
        } = self.phase
        else {
            return Err("no decision to retry");
        };
        spend_retry(retries, attempt, self.model_retries)
    }

    pub fn retry_tool(&mut self, step: usize, index: usize, attempt: usize) -> Result<bool> {
        let limit = self.tool_retries;
        self.batch(step)?.retry(index, attempt, limit)
    }

    pub fn step(&self) -> usize {
        self.step
    }

    pub fn terminal(&self) -> Result<Terminal> {
        match self.phase {
            Phase::Finished(reason) => Ok(reason),
            _ => Err("run is not terminal"),
        }
    }

    pub fn advance(&mut self, stop: bool) -> Result<Action> {
        match self.phase {
            // A published batch must be paired even if stopped before dispatch.
            Phase::Tools {
                ref mut batch,
                ref mut started,
            } if !*started => {
                *started = true;
                if stop {
                    batch.stop();
                }
                return Ok(Action::Tools);
            }
            Phase::Ready => {}
            _ => return Err("run has an outstanding action or is finished"),
        }
        if self.cancelled || stop || self.step >= self.limit {
            let reason = if self.cancelled || stop {
                Terminal::Cancelled
            } else {
                Terminal::Exhausted
            };
            self.phase = Phase::Finished(reason);
            return Ok(Action::Terminal(reason));
        }
        self.step += 1;
        let routing = std::mem::take(&mut self.route_first);
        self.phase = Phase::Deciding {
            routing,
            retries: 0,
        };
        Ok(if routing {
            Action::Route
        } else {
            Action::Model
        })
    }

    pub fn replan(&mut self, handoff: bool) -> Result<()> {
        // A revision can arrive during the durable M4 decision commit. No
        // slots have been issued and these proposed IDs were never consumed.
        if !handoff && matches!(self.phase, Phase::Tools { started: false, .. }) {
            self.phase = Phase::Ready;
            return Ok(());
        }
        let Phase::Deciding { routing, .. } = self.phase else {
            return Err("no model decision in flight");
        };
        if handoff {
            if !routing {
                return Err("only the initial route can refund a step");
            }
            self.step -= 1;
        }
        self.phase = Phase::Ready;
        Ok(())
    }

    pub fn respond(&mut self, ids: Vec<String>) -> Result<bool> {
        if !matches!(self.phase, Phase::Deciding { .. }) {
            return Err("unexpected provider response");
        }
        if ids.is_empty() {
            self.phase = Phase::Finished(if !self.completed_calls.is_empty() {
                Terminal::ToolsCompleted
            } else {
                Terminal::NoTools
            });
            Ok(false)
        } else {
            if ids.iter().any(|id| self.completed_calls.contains(id)) {
                return Err(DUPLICATE_CALL_ID);
            }
            self.phase = Phase::Tools {
                batch: Batch::new(ids)?,
                started: false,
            };
            Ok(true)
        }
    }

    pub fn batch(&mut self, step: usize) -> Result<&mut Batch> {
        if step == self.step
            && let Phase::Tools {
                batch,
                started: true,
            } = &mut self.phase
        {
            return Ok(batch);
        }
        Err("unexpected or stale tool batch")
    }

    pub fn accept(&mut self, step: usize, ids: &[String]) -> Result<()> {
        let batch = self.batch(step)?;
        batch.verify(ids)?;
        self.cancelled = batch.stopped();
        self.completed_calls.extend(ids.iter().cloned());
        self.phase = Phase::Ready;
        Ok(())
    }

    pub fn interrupt(&mut self, provider_error: bool) -> Result<()> {
        if matches!(self.phase, Phase::Finished(_)) {
            return Err("terminal outcome already decided");
        }
        if !provider_error
            && matches!(
                self.phase,
                Phase::Deciding { .. } | Phase::Tools { started: false, .. }
            )
        {
            self.step -= 1;
        }
        self.phase = Phase::Finished(if provider_error {
            Terminal::ProviderError
        } else {
            Terminal::Cancelled
        });
        Ok(())
    }
}

fn spend_retry(used: &mut usize, attempt: usize, limit: usize) -> Result<bool> {
    if used.checked_add(1) != Some(attempt) {
        return Err("stale or skipped retry attempt");
    }
    if *used == limit {
        return Ok(false);
    }
    *used = attempt;
    Ok(true)
}
