//! Synchronous, non-blocking lane transitions. Futures live on the Python
//! event loop; Python cannot mint a task, slice or batch handle from an ID.
use nahida_session_core::{
    Batch, Coordinator, Error, Input, Lane, LaneId, Mode, Outcome, OwnerId, Phase, Receipt,
    RequestId, SessionId, Slice, TaskKey,
};
use pyo3::exceptions::{PyBlockingIOError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;

fn rejected(reason: Error) -> PyErr {
    PyRuntimeError::new_err(format!("session transition rejected: {reason:?}"))
}

#[pyclass(frozen, module = "nahida_exec_native")]
struct SessionTask(TaskKey);

#[pymethods]
impl SessionTask {
    #[getter]
    fn number(&self) -> u64 {
        self.0.number()
    }
}

#[pyclass(frozen, module = "nahida_exec_native")]
struct SessionSlice(Slice);

#[pymethods]
impl SessionSlice {
    #[getter]
    fn number(&self) -> u64 {
        self.0.task().number()
    }
    #[getter]
    fn revision(&self) -> u64 {
        self.0.revision()
    }
}

#[pyclass(frozen, module = "nahida_exec_native")]
struct SessionBatch(Batch);

/// One instance per resolved session, owned by ActiveRunTracker. Each
/// incarnation gets a fresh epoch, even after its weak reference expires.
#[pyclass(module = "nahida_exec_native")]
struct SessionLane {
    core: Coordinator,
    id: LaneId,
}

impl SessionLane {
    fn lane(&mut self) -> PyResult<&mut Lane> {
        self.core.lane(self.id).map_err(rejected)
    }
}

#[pymethods]
impl SessionLane {
    #[new]
    fn new(epoch: u128, session: u64, capacity: usize) -> PyResult<Self> {
        if epoch == 0 || capacity == 0 {
            return Err(PyValueError::new_err("invalid lane identity or capacity"));
        }
        let mut core = Coordinator::new(epoch, 1, capacity);
        // Both outer-turn and sliced drivers queue here. Outer-turn drivers
        // keep the same grant through persistence and never call pause().
        let id = core
            .open(SessionId(session), Mode::Sliced)
            .map_err(rejected)?;
        Ok(Self { core, id })
    }

    fn submit(
        &mut self,
        owner: u64,
        requests: Vec<u64>,
        proactive: bool,
        deadline: u64,
    ) -> PyResult<SessionTask> {
        self.lane()?
            .submit(Input {
                owner: OwnerId(owner),
                requests: requests.into_iter().map(RequestId).collect(),
                proactive,
                deadline,
            })
            .map(SessionTask)
            .map_err(|reason| match reason {
                Error::Capacity => PyBlockingIOError::new_err("Session task capacity reached"),
                other => rejected(other),
            })
    }

    fn advance(&mut self, now: u64) -> PyResult<()> {
        self.core.advance_to(now).map_err(rejected)
    }

    fn grant(&mut self) -> PyResult<Option<SessionSlice>> {
        match self.lane()?.grant() {
            Ok(s) => Ok(s.map(SessionSlice)),
            Err(Error::Busy) => Ok(None),
            Err(e) => Err(rejected(e)),
        }
    }

    fn current(&mut self, slice: &SessionSlice) -> PyResult<bool> {
        Ok(self.lane()?.check_current(slice.0).is_ok())
    }

    fn stopped(&mut self, task: &SessionTask) -> PyResult<bool> {
        Ok(self
            .lane()?
            .stop_reason(task.0)
            .map_err(rejected)?
            .is_some())
    }

    fn amend(&mut self, task: &SessionTask, revision: u64) -> PyResult<u64> {
        self.lane()?.amend(task.0, revision).map_err(rejected)
    }

    fn pause(&mut self, slice: &SessionSlice, calls: usize) -> PyResult<SessionBatch> {
        // Slot zero is the driver barrier. Workers completing in any order
        // cannot enqueue a continuation until the consumer is waiting for it.
        if calls > 255 {
            return Err(PyValueError::new_err("too many tool calls"));
        }
        let lane = self.lane()?;
        if calls == 0 {
            lane.suspend(slice.0)
        } else {
            lane.park(slice.0, &(0..=calls as u64).collect::<Vec<_>>())
        }
        .map(SessionBatch)
        .map_err(rejected)
    }

    fn receipt(&mut self, batch: &SessionBatch, slot: u64) -> PyResult<bool> {
        let status = self.lane()?.receipt(batch.0, slot).map_err(rejected)?;
        Ok(matches!(status, Receipt::Ready | Receipt::Replan))
    }

    fn stop(&mut self, task: &SessionTask) -> PyResult<bool> {
        self.lane()?.request_stop(task.0).map_err(rejected)
    }

    /// Called after the driver joined. A revoked holder must return the
    /// original slice, not a task ID or a slice from another epoch.
    #[pyo3(signature=(task, slice, success))]
    fn seal(
        &mut self,
        task: &SessionTask,
        slice: Option<&SessionSlice>,
        success: bool,
    ) -> PyResult<()> {
        let lane = self.lane()?;
        match lane.phase(task.0).map_err(rejected)? {
            Phase::Deciding => {
                let s = slice.ok_or_else(|| rejected(Error::Stale))?.0;
                if s.task() != task.0 {
                    return Err(rejected(Error::Stale));
                }
                if lane.stop_reason(task.0).map_err(rejected)?.is_some() {
                    lane.discard(s).map_err(rejected)
                } else {
                    lane.finish(
                        s,
                        if success {
                            Outcome::Completed
                        } else {
                            Outcome::Failed
                        },
                    )
                    .map_err(rejected)
                }
            }
            Phase::Waiting => lane.driver_drained(task.0).map_err(rejected),
            Phase::Committing(Outcome::Stopped(_)) => Ok(()),
            _ => Err(rejected(Error::WrongPhase)),
        }
    }

    fn committed(&mut self, task: &SessionTask) -> PyResult<()> {
        self.lane()?.committed(task.0).map_err(rejected)?;
        Ok(())
    }
}

pub(super) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<SessionLane>()?;
    module.add_class::<SessionTask>()?;
    module.add_class::<SessionSlice>()?;
    module.add_class::<SessionBatch>()
}
