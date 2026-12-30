use crate::{DUPLICATE_CALL_ID, Result};
use std::collections::HashSet;
use std::ops::Range;

/// The call ID pairs messages; the slot identifies an invocation. Only the
/// active segment may submit receipts. A stopped suffix is cleanup-only.
pub struct Batch {
    ids: Vec<String>,
    parallel: Vec<bool>,
    limit: usize,
    segment: Range<usize>,
    // A receipt retires a slot and its retry counter atomically.
    retries: Vec<Option<usize>>,
    remaining: usize,
    stopped: bool,
}

impl Batch {
    pub fn new(ids: Vec<String>) -> Result<Self> {
        if ids.len() > 1 {
            let mut seen = HashSet::with_capacity(ids.len());
            if ids.iter().any(|id| !seen.insert(id)) {
                return Err(DUPLICATE_CALL_ID);
            }
        }
        Ok(Self {
            retries: vec![Some(0); ids.len()],
            ids,
            parallel: Vec::new(),
            limit: 0,
            segment: 0..0,
            remaining: 0,
            stopped: false,
        })
    }

    pub fn plan(&mut self, ids: &[String], mut safe: Vec<bool>, limit: usize) -> Result<()> {
        if self.limit != 0 || limit == 0 || ids != self.ids || safe.len() != ids.len() {
            return Err("invalid or repeated batch plan");
        }
        if limit == 1 {
            safe.fill(false);
        }
        self.parallel = safe;
        self.limit = limit;
        Ok(())
    }

    pub(crate) fn stop(&mut self) {
        self.stopped = true;
    }

    pub(crate) fn stopped(&self) -> bool {
        self.stopped
    }

    /// Return [start, end) and worker count. Zero workers denotes a serial
    /// call in the driver task. Cancellation never grants another segment.
    pub fn segment(&mut self, stop: bool) -> Result<Option<(usize, usize, usize)>> {
        if self.limit == 0 || self.remaining != 0 {
            return Err("batch not prepared or missing receipts");
        }
        let start = self.segment.end;
        self.stopped |= stop;
        if self.stopped {
            self.segment = start..self.ids.len();
            self.remaining = self.segment.len();
            return Ok(None);
        }
        if start == self.ids.len() {
            return Ok(None);
        }
        let safe = self.parallel[start];
        let count = if safe {
            self.parallel[start..]
                .iter()
                .take_while(|&&flag| flag)
                .count()
        } else {
            1
        };
        self.segment = start..start + count;
        self.remaining = count;
        Ok(Some((
            start,
            self.segment.end,
            if safe { count.min(self.limit) } else { 0 },
        )))
    }

    pub(crate) fn retry(&mut self, index: usize, attempt: usize, limit: usize) -> Result<bool> {
        if self.stopped || !self.segment.contains(&index) {
            return Err("retry outside active segment");
        }
        let used = self.retries[index]
            .as_mut()
            .ok_or("tool already finished")?;
        crate::spend_retry(used, attempt, limit)
    }

    pub fn receipt(&mut self, index: usize, id: &str) -> Result<()> {
        if self.stopped {
            return Err("stopped slots require cancellation receipts");
        }
        self.complete(index, id)
    }

    pub fn cancelled_receipt(&mut self, index: usize, id: &str) -> Result<()> {
        if !self.stopped {
            return Err("no stopped suffix");
        }
        self.complete(index, id)
    }

    fn complete(&mut self, index: usize, id: &str) -> Result<()> {
        if !self.segment.contains(&index)
            || self.ids[index] != id
            || self.retries[index].take().is_none()
        {
            return Err("duplicate, mismatched or out-of-segment receipt");
        }
        self.remaining -= 1;
        Ok(())
    }

    pub fn verify(&self, ids: &[String]) -> Result<()> {
        if self.remaining != 0 || self.segment.end != self.ids.len() || self.ids != ids {
            return Err("incomplete or reordered batch");
        }
        Ok(())
    }
}
