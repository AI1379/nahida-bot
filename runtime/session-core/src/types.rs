//! Opaque correlation keys. They do not authenticate actors or permit effects.

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct SessionId(pub u64);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct OwnerId(pub u64);

/// Already scoped by the trusted input adapter; not a raw platform message ID.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct RequestId(pub u64);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub(crate) struct TaskId(pub(crate) u64);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct LaneId {
    pub(crate) host: u128,
    pub(crate) session: SessionId,
    pub(crate) generation: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct TaskKey {
    pub(crate) lane: LaneId,
    pub(crate) id: TaskId,
}

impl TaskKey {
    /// A local wake-up index only. All state changes require the complete key.
    pub fn number(self) -> u64 {
        self.id.0
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RunId(pub(crate) LaneId, pub(crate) u64);

/// A model decision opportunity, never an authorization for an external action.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Slice {
    pub(crate) task: TaskKey,
    pub(crate) run: RunId,
    pub(crate) sequence: u64,
    pub(crate) revision: u64,
}

impl Slice {
    pub fn task(self) -> TaskKey {
        self.task
    }
    pub fn run(self) -> RunId {
        self.run
    }
    pub fn revision(self) -> u64 {
        self.revision
    }
}

/// At most one batch per slice. A call slot has meaning only inside that batch.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Batch(pub(crate) Slice);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    WholeTurn,
    Sliced,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stop {
    Requested,
    Expired,
    Invalidated,
    Shutdown,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Completed,
    Failed,
    Stopped(Stop),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    Ready,
    Deciding,
    Waiting,
    /// Necessary writes have not been acknowledged. This is not a terminal fact.
    Committing(Outcome),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    Capacity,
    Draining,
    Busy,
    BadInput,
    DuplicateInput,
    Stale,
    WrongPhase,
    Expired,
    ClockReversed,
    SequenceExhausted,
}

#[derive(Debug)]
pub struct Input {
    pub owner: OwnerId,
    pub requests: Vec<RequestId>,
    pub proactive: bool,
    /// Absolute deadline on the coordinator's monotonic clock, not a new budget per slice.
    pub deadline: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Receipt {
    Pending,
    Ready,
    /// Old operation acknowledged for cleanup only. Its result is not current.
    Replan,
    Stopped,
}
