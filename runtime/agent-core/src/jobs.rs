use crate::Result;
use std::collections::{HashSet, VecDeque};

/// One poll of the due-time index. The host reads at most scan_limit rows
/// and performs the selected compare-and-set writes in the same transaction.
pub struct ClaimPlan {
    now: String,
    excluded: HashSet<String>,
    available: usize,
}

impl ClaimPlan {
    pub fn new(now: String, available: usize, excluded: Vec<String>) -> Self {
        Self {
            now,
            available,
            excluded: excluded.into_iter().collect(),
        }
    }

    pub fn scan_limit(&self) -> usize {
        self.available.saturating_add(self.excluded.len())
    }

    pub fn select(self, rows: Vec<(String, String)>) -> Vec<usize> {
        // Both times use the same canonical UTC text as the SQLite index.
        let mut seen = self.excluded;
        rows.into_iter()
            .enumerate()
            .filter(|(_, (id, due))| due <= &self.now && seen.insert(id.clone()))
            .take(self.available)
            .map(|(i, _)| i)
            .collect()
    }
}

/// Background subagents wait in submission order. A cancellation between
/// promotion and first poll releases the granted slot just like a running job.
pub struct BackgroundQueue {
    limit: usize,
    running: HashSet<String>,
    waiting: VecDeque<String>,
}

impl BackgroundQueue {
    pub fn new(limit: usize) -> Result<Self> {
        if limit == 0 {
            return Err("background concurrency must be positive");
        }
        Ok(Self {
            limit,
            running: HashSet::new(),
            waiting: VecDeque::new(),
        })
    }

    pub fn submit(&mut self, id: String) -> Result<bool> {
        if self.running.contains(&id) || self.waiting.contains(&id) {
            return Err("duplicate background job");
        }
        if self.running.len() < self.limit {
            self.running.insert(id);
            Ok(true)
        } else {
            self.waiting.push_back(id);
            Ok(false)
        }
    }

    pub fn release(&mut self, id: &str) -> Result<Option<String>> {
        if self.running.remove(id) {
            let next = self.waiting.pop_front();
            if let Some(ref key) = next {
                self.running.insert(key.clone());
            }
            return Ok(next);
        }
        let pos = self
            .waiting
            .iter()
            .position(|key| key == id)
            .ok_or("unknown background job")?;
        self.waiting.remove(pos);
        Ok(None)
    }
}

pub fn child_status(terminal: &str, has_text: bool) -> &'static str {
    match terminal {
        "completed" if has_text => "succeeded",
        "cancelled" => "cancelled",
        _ => "failed",
    }
}
