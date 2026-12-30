/// Persisted for one run, including retries, handoffs and tool waits.
#[derive(Default)]
pub struct Compaction {
    attempts: usize,
    last_step: Option<usize>,
    stopped: &'static str,
}

impl Compaction {
    pub fn attempts(&self) -> usize {
        self.attempts
    }
    pub fn stopped(&self) -> &'static str {
        self.stopped
    }

    pub fn begin(&mut self, step: usize, limit: usize, cooldown: usize) -> bool {
        if !self.stopped.is_empty() {
            return false;
        }
        if self.attempts >= limit {
            self.stopped = "attempt_limit";
        } else if self
            .last_step
            .is_some_and(|last| step.saturating_sub(last) <= cooldown)
        {
            self.stopped = "rapid_refill";
        } else {
            self.attempts += 1;
            self.last_step = Some(step);
            return true;
        }
        false
    }

    pub fn failed(&mut self) {
        self.stopped = "summary_failed";
    }

    pub fn evaluate(
        &mut self,
        before: usize,
        after: usize,
        tool_tokens: usize,
        soft_limit: usize,
        min_savings: f64,
    ) -> bool {
        if !(0.0..1.0).contains(&min_savings) {
            self.stopped = "invalid_min_savings";
            return false;
        }
        if after >= before {
            self.stopped = "no_token_reduction";
            return false;
        }
        if after.saturating_sub(tool_tokens) > soft_limit {
            self.stopped = "still_over_budget";
        } else if ((before - after) as f64) < before as f64 * min_savings {
            self.stopped = "low_savings";
        }
        true
    }
}
