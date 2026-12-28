//! Deterministic session coordination. No I/O or Python in the core.
//! A single owner serializes transitions. Advance the clock before each input;
//! notify drivers only after the transition.
#![forbid(unsafe_code)]

pub mod graph;
pub mod permits;
mod ready;
mod types;

use ready::{Kind, ReadyQueue};
use std::collections::{HashMap, HashSet};
pub use types::*;

/// A host must supply a fresh epoch at every startup. Reopening a drained session
/// also changes its generation, even when every local counter starts at one.
pub struct Coordinator {
    epoch: u128,
    generation: u64,
    lanes: HashMap<SessionId, Lane>,
    max_sessions: usize,
    max_tasks_per_lane: usize,
    now: u64,
    shutdown: bool,
}

impl Coordinator {
    pub fn new(epoch: u128, max_sessions: usize, max_tasks_per_lane: usize) -> Self {
        Self {
            epoch,
            generation: 0,
            lanes: HashMap::new(),
            max_sessions,
            max_tasks_per_lane,
            now: 0,
            shutdown: false,
        }
    }

    /// The caller supplies a resolved session key, not a channel or scheduling entrypoint.
    pub fn open(&mut self, session: SessionId, mode: Mode) -> Result<LaneId, Error> {
        if self.shutdown {
            return Err(Error::Draining);
        }
        if let Some(lane) = self.lanes.get(&session) {
            if lane.draining || lane.mode != mode {
                return Err(Error::Busy);
            }
            return Ok(lane.id);
        }
        if self.lanes.len() >= self.max_sessions {
            return Err(Error::Capacity);
        }
        self.generation = self
            .generation
            .checked_add(1)
            .ok_or(Error::SequenceExhausted)?;
        let id = LaneId {
            host: self.epoch,
            session,
            generation: self.generation,
        };
        self.lanes.insert(
            session,
            Lane {
                id,
                mode,
                limit: self.max_tasks_per_lane,
                now: self.now,
                draining: false,
                next_task: 0,
                next_slice: 0,
                tasks: HashMap::new(),
                ready: ReadyQueue::default(),
                holder: None,
            },
        );
        Ok(id)
    }

    pub fn lane(&mut self, id: LaneId) -> Result<&mut Lane, Error> {
        self.lanes
            .get_mut(&id.session)
            .filter(|l| l.id == id)
            .ok_or(Error::Stale)
    }

    pub fn close(&mut self, id: LaneId) -> Result<(), Error> {
        if !self.lane(id)?.tasks.is_empty() {
            return Err(Error::Busy);
        }
        self.lanes.remove(&id.session);
        Ok(())
    }

    /// Time is injected so an entire trace (including ties) is replayable.
    pub fn advance_to(&mut self, now: u64) -> Result<(), Error> {
        if now < self.now {
            return Err(Error::ClockReversed);
        }
        self.now = now;
        for lane in self.lanes.values_mut() {
            lane.now = now;
            lane.stop_matching(Stop::Expired, |input| input.deadline <= now);
        }
        Ok(())
    }

    pub fn shutdown(&mut self) {
        self.shutdown = true;
        for lane in self.lanes.values_mut() {
            lane.drain(Stop::Shutdown);
        }
    }
}

pub struct Lane {
    id: LaneId,
    mode: Mode,
    limit: usize,
    now: u64,
    draining: bool,
    next_task: u64,
    next_slice: u64,
    // Always use the complete key for callbacks. Equal local counters across
    // sessions, host restarts or a reopened lane must not alias each other.
    tasks: HashMap<TaskKey, Work>,
    ready: ReadyQueue,
    holder: Option<Slice>,
}

struct Work {
    input: Input,
    run: Option<RunId>,
    revision: u64,
    stop: Option<Stop>,
    phase: Phase,
    batch: Option<(Batch, HashSet<u64>)>,
}

impl Work {
    fn mark_stopped(&mut self, reason: Stop, id: TaskId, ready: &mut ReadyQueue) -> bool {
        if self.stop.is_some() || matches!(self.phase, Phase::Committing(_)) {
            return false;
        }
        self.stop = Some(reason);
        // A ready task has no in-flight driver or receipts. All other tasks
        // must still acknowledge the current slice or finish draining a batch.
        if self.phase == Phase::Ready {
            ready.remove(id);
            self.phase = Phase::Committing(Outcome::Stopped(reason));
        }
        true
    }

    fn kind(&self) -> Kind {
        if self.input.proactive {
            Kind::Proactive
        } else if self.run.is_some() {
            Kind::Resume
        } else {
            Kind::Fresh
        }
    }
}

impl Lane {
    fn work(&self, key: TaskKey) -> Result<&Work, Error> {
        self.tasks.get(&key).ok_or(Error::Stale)
    }

    fn work_mut(&mut self, key: TaskKey) -> Result<&mut Work, Error> {
        self.tasks.get_mut(&key).ok_or(Error::Stale)
    }

    pub fn phase(&self, key: TaskKey) -> Result<Phase, Error> {
        Ok(self.work(key)?.phase)
    }

    pub fn input(&self, key: TaskKey) -> Result<&Input, Error> {
        Ok(&self.work(key)?.input)
    }

    pub fn stop_reason(&self, key: TaskKey) -> Result<Option<Stop>, Error> {
        Ok(self.work(key)?.stop)
    }

    /// Deduplication here is for live requests only. Durable replay protection
    /// belongs to the trusted input store and is not implied by this map.
    pub fn submit(&mut self, input: Input) -> Result<TaskKey, Error> {
        if self.draining {
            return Err(Error::Draining);
        }
        if input.deadline <= self.now {
            return Err(Error::Expired);
        }
        if self.tasks.len() >= self.limit {
            return Err(Error::Capacity);
        }
        if input.requests.is_empty() || input.requests.len() > 256 {
            return Err(Error::BadInput);
        }
        let ids: HashSet<_> = input.requests.iter().copied().collect();
        if ids.len() != input.requests.len()
            || self
                .tasks
                .values()
                .any(|w| w.input.requests.iter().any(|r| ids.contains(r)))
        {
            return Err(Error::DuplicateInput);
        }
        self.next_task = self
            .next_task
            .checked_add(1)
            .ok_or(Error::SequenceExhausted)?;
        let id = TaskId(self.next_task);
        let work = Work {
            input,
            run: None,
            revision: 0,
            stop: None,
            phase: Phase::Ready,
            batch: None,
        };
        self.ready.push(id, work.input.owner, work.kind());
        let key = TaskKey { lane: self.id, id };
        self.tasks.insert(key, work);
        Ok(key)
    }

    /// Selection and reservation are one transition. An outstanding revoked
    /// decision still owns the slot until its driver reports that it stopped.
    pub fn grant(&mut self) -> Result<Option<Slice>, Error> {
        if self.holder.is_some() {
            return Err(Error::Busy);
        }
        let sequence = self
            .next_slice
            .checked_add(1)
            .ok_or(Error::SequenceExhausted)?;
        let Some(id) = self.ready.pop() else {
            return Ok(None);
        };
        let task = TaskKey { lane: self.id, id };
        let w = self.tasks.get_mut(&task).expect("queued work must be live");
        debug_assert_eq!(w.phase, Phase::Ready);
        let run = *w.run.get_or_insert(RunId(self.id, sequence));
        let slice = Slice {
            task,
            run,
            sequence,
            revision: w.revision,
        };
        self.next_slice = sequence;
        w.phase = Phase::Deciding;
        self.holder = Some(slice);
        Ok(Some(slice))
    }

    fn check_holder(&self, slice: Slice) -> Result<&Work, Error> {
        if self.holder != Some(slice) {
            return Err(Error::Stale);
        }
        let w = self.work(slice.task)?;
        if w.phase != Phase::Deciding {
            return Err(Error::WrongPhase);
        }
        Ok(w)
    }

    pub fn check_current(&self, slice: Slice) -> Result<(), Error> {
        let w = self.check_holder(slice)?;
        if w.revision != slice.revision || w.stop.is_some() {
            return Err(Error::Stale);
        }
        Ok(())
    }

    pub fn amend(&mut self, key: TaskKey, expected: u64) -> Result<u64, Error> {
        let mode = self.mode;
        let w = self.work_mut(key)?;
        // A compatibility driver cannot safely suspend mid-turn. Its caller
        // must request stop and drain the old run before starting a replacement.
        if mode == Mode::WholeTurn {
            return Err(Error::WrongPhase);
        }
        if w.stop.is_some() || w.revision != expected || matches!(w.phase, Phase::Committing(_)) {
            return Err(Error::Stale);
        }
        let revision = expected.checked_add(1).ok_or(Error::SequenceExhausted)?;
        w.revision = revision;
        Ok(revision)
    }

    /// Only the exact old holder may acknowledge a revoked in-flight decision.
    pub fn discard(&mut self, slice: Slice) -> Result<(), Error> {
        let w = self.check_holder(slice)?;
        if let Some(reason) = w.stop {
            self.work_mut(slice.task)?.phase = Phase::Committing(Outcome::Stopped(reason));
        } else if w.revision != slice.revision {
            self.requeue(slice.task)?;
            self.holder = None;
        } else {
            return Err(Error::WrongPhase);
        }
        Ok(())
    }

    fn requeue(&mut self, key: TaskKey) -> Result<(), Error> {
        let w = self.tasks.get_mut(&key).ok_or(Error::Stale)?;
        w.phase = Phase::Ready;
        self.ready.push(key.id, w.input.owner, w.kind());
        Ok(())
    }

    /// Record a complete set of operation slots before handing off the lane.
    pub fn park(&mut self, slice: Slice, calls: &[u64]) -> Result<Batch, Error> {
        self.check_current(slice)?;
        self.wait_for(slice, calls)
    }

    /// Hand back the slot without authorizing any operation (retry/backoff,
    /// compaction or discarded draft). An amended driver can safely suspend;
    /// unlike `discard`, it isn't ready until the Python driver re-enters.
    pub fn suspend(&mut self, slice: Slice) -> Result<Batch, Error> {
        self.check_holder(slice)?;
        self.wait_for(slice, &[0])
    }

    fn wait_for(&mut self, slice: Slice, calls: &[u64]) -> Result<Batch, Error> {
        if self.mode == Mode::WholeTurn {
            return Err(Error::WrongPhase);
        }
        if calls.is_empty() || calls.len() > 256 {
            return Err(Error::BadInput);
        }
        let slots: HashSet<_> = calls.iter().copied().collect();
        if slots.len() != calls.len() {
            return Err(Error::BadInput);
        }
        let batch = Batch(slice);
        let w = self.work_mut(slice.task)?;
        w.batch = Some((batch, slots));
        w.phase = Phase::Waiting;
        self.holder = None;
        Ok(batch)
    }

    /// Reports are facts, not permission to deliver. A revised batch can drain
    /// without transferring an old response into the new decision.
    pub fn receipt(&mut self, batch: Batch, call: u64) -> Result<Receipt, Error> {
        let key = batch.0.task;
        let w = self.work_mut(key)?;
        let (active, slots) = w.batch.as_mut().ok_or(Error::Stale)?;
        if *active != batch || !slots.remove(&call) {
            return Err(Error::Stale);
        }
        if !slots.is_empty() {
            return Ok(Receipt::Pending);
        }
        w.batch = None;
        if let Some(reason) = w.stop {
            w.phase = Phase::Committing(Outcome::Stopped(reason));
            return Ok(Receipt::Stopped);
        }
        let revised = batch.0.revision != w.revision;
        self.requeue(key)?;
        Ok(if revised {
            Receipt::Replan
        } else {
            Receipt::Ready
        })
    }

    pub fn request_stop(&mut self, key: TaskKey) -> Result<bool, Error> {
        let w = self.tasks.get_mut(&key).ok_or(Error::Stale)?;
        Ok(w.mark_stopped(Stop::Requested, key.id, &mut self.ready))
    }

    /// A joined driver can end during a backoff, or before dispatching every
    /// call of an interrupted batch. This is NOT proof of resource cleanup.
    /// Late effects still need their own lease and receipt reconciliation.
    pub fn driver_drained(&mut self, key: TaskKey) -> Result<(), Error> {
        let w = self.work_mut(key)?;
        let reason = w.stop.ok_or(Error::WrongPhase)?;
        if w.phase != Phase::Waiting {
            return Err(Error::WrongPhase);
        }
        w.batch = None;
        w.phase = Phase::Committing(Outcome::Stopped(reason));
        Ok(())
    }

    fn stop_matching(&mut self, reason: Stop, filter: impl Fn(&Input) -> bool) {
        for (key, work) in &mut self.tasks {
            if filter(&work.input) {
                work.mark_stopped(reason, key.id, &mut self.ready);
            }
        }
    }

    fn drain(&mut self, reason: Stop) {
        self.draining = true;
        self.stop_matching(reason, |_| true);
    }

    pub fn invalidate(&mut self) {
        self.drain(Stop::Invalidated);
    }

    /// A driver's `done` seals the outcome, but cannot start another decision.
    pub fn finish(&mut self, slice: Slice, outcome: Outcome) -> Result<(), Error> {
        self.check_current(slice)?;
        if matches!(outcome, Outcome::Stopped(_)) {
            return Err(Error::BadInput);
        }
        self.work_mut(slice.task)?.phase = Phase::Committing(outcome);
        Ok(())
    }

    /// Only a trusted storage acknowledgement may complete a sealed task. No
    /// receipt means no release: callers must reconcile an unknown commit.
    pub fn committed(&mut self, key: TaskKey) -> Result<Outcome, Error> {
        let Phase::Committing(outcome) = self.work(key)?.phase else {
            return Err(Error::WrongPhase);
        };
        if self.holder.is_some_and(|s| s.task == key) {
            self.holder = None;
        }
        self.tasks.remove(&key);
        Ok(outcome)
    }
}
