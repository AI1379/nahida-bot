//! M4.2: parent/child provenance, observation waits and cancellation closure.
//! Pure in-memory state; the caller executes the returned cancellation set.

use std::collections::{HashMap, HashSet, VecDeque};

/// Recent terminal records stay so late stops/waits see the winning outcome.
const TERMINAL_LIMIT: usize = 256;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Status {
    Queued,
    Running,
    Succeeded,
    Failed,
    TimedOut,
    Cancelled,
    Lost,
}

impl Status {
    const NAMES: [(Self, &'static str); 7] = [
        (Self::Queued, "queued"),
        (Self::Running, "running"),
        (Self::Succeeded, "succeeded"),
        (Self::Failed, "failed"),
        (Self::TimedOut, "timed_out"),
        (Self::Cancelled, "cancelled"),
        (Self::Lost, "lost"),
    ];

    fn is_terminal(self) -> bool {
        !matches!(self, Self::Queued | Self::Running)
    }

    pub fn parse(value: &str) -> Result<Self, Error> {
        Self::NAMES
            .iter()
            .find_map(|(status, name)| (*name == value).then_some(*status))
            .ok_or(Error::BadStatus)
    }

    pub fn as_str(self) -> &'static str {
        Self::NAMES
            .iter()
            .find_map(|(status, name)| (*status == self).then_some(*name))
            .expect("Status::NAMES covers every variant")
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    Unknown,
    Duplicate,
    BadParent,
    BadStatus,
    Forbidden,
    SelfWait,
    WaitCycle,
    SameSession,
}

impl Error {
    pub fn message(self) -> &'static str {
        match self {
            Self::Unknown => "unknown task",
            Self::Duplicate => "task already registered",
            Self::BadParent => "parent task is unavailable for this requester",
            Self::BadStatus => "unknown task status",
            Self::Forbidden => "task belongs to another requester",
            Self::SelfWait => "would_deadlock: task cannot wait for itself",
            Self::WaitCycle => "would_deadlock: wait cycle",
            Self::SameSession => "would_deadlock: waiter holds the session the target needs",
        }
    }
}

#[derive(Debug)]
struct Task {
    requester: String,
    session: String,
    parent: Option<String>,
    attached: bool,
    status: Status,
}

/// `cancelled` are tasks the caller must cancel now; `status` may predate the call.
#[derive(Debug, PartialEq, Eq)]
pub struct Settlement {
    pub status: Status,
    pub cancelled: Vec<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskInfo {
    pub task_id: String,
    pub requester_session_id: String,
    pub session_id: String,
    pub parent_task_id: Option<String>,
    pub attached: bool,
    pub status: Status,
    pub waiting_for: Vec<String>,
}

#[derive(Debug, Default)]
pub struct TaskGraph {
    tasks: HashMap<String, Task>,
    // Parallel callers can observe the same target. A timeout removes one
    // observer, not the edge still required by other waiters.
    waits: HashMap<String, HashMap<String, usize>>,
    terminal: VecDeque<String>,
}

impl TaskGraph {
    pub fn new() -> Self {
        Self::default()
    }

    /// A parent must exist for the same requester; attached children need it live.
    pub fn register(
        &mut self,
        task_id: &str,
        requester_session_id: &str,
        session_id: &str,
        parent_task_id: Option<&str>,
        attached: bool,
    ) -> Result<(), Error> {
        if self.tasks.contains_key(task_id) {
            return Err(Error::Duplicate);
        }
        let parent = match parent_task_id {
            Some(id) => {
                let task = self.tasks.get(id).ok_or(Error::BadParent)?;
                if task.requester != requester_session_id {
                    return Err(Error::Forbidden);
                }
                if attached && task.status.is_terminal() {
                    return Err(Error::BadParent);
                }
                Some(id.to_owned())
            }
            None if attached => return Err(Error::BadParent),
            None => None,
        };
        self.tasks.insert(
            task_id.to_owned(),
            Task {
                requester: requester_session_id.to_owned(),
                session: session_id.to_owned(),
                parent,
                attached,
                status: Status::Queued,
            },
        );
        Ok(())
    }

    /// Work terminal while queued (cancelled) never starts; release its slot.
    pub fn start(&mut self, task_id: &str) -> Result<bool, Error> {
        let task = self.tasks.get_mut(task_id).ok_or(Error::Unknown)?;
        if task.status != Status::Queued {
            return Ok(false);
        }
        task.status = Status::Running;
        Ok(true)
    }

    /// First terminal wins; a finishing parent also closes attached descendants.
    pub fn finish(&mut self, task_id: &str, status: Status) -> Result<Settlement, Error> {
        if !status.is_terminal() {
            return Err(Error::BadStatus);
        }
        let current = self.tasks.get(task_id).ok_or(Error::Unknown)?.status;
        if current.is_terminal() {
            return Ok(Settlement {
                status: current,
                cancelled: Vec::new(),
            });
        }
        let cancelled = self.retire(task_id, status);
        self.prune_terminal();
        Ok(Settlement { status, cancelled })
    }

    /// Observation only: reject self-waits, cycles and same-session waits.
    pub fn wait(
        &mut self,
        observer: Option<&str>,
        target: &str,
        requester_session_id: &str,
    ) -> Result<Status, Error> {
        let (owner, session, status) = {
            let task = self.tasks.get(target).ok_or(Error::Unknown)?;
            (task.requester.clone(), task.session.clone(), task.status)
        };
        if owner != requester_session_id {
            return Err(Error::Forbidden);
        }
        let Some(observer) = observer else {
            return Ok(status);
        };
        if observer == target {
            return Err(Error::SelfWait);
        }
        let held_session = match self.tasks.get(observer) {
            Some(watcher) => {
                if watcher.requester != requester_session_id {
                    return Err(Error::Forbidden);
                }
                watcher.session.clone()
            }
            // An unregistered (root) caller still holds its requester session.
            None => requester_session_id.to_owned(),
        };
        if session == held_session {
            return Err(Error::SameSession);
        }
        if status.is_terminal() {
            return Ok(status);
        }
        let mut seen = HashSet::new();
        let mut stack = vec![target];
        while let Some(id) = stack.pop() {
            if id == observer {
                return Err(Error::WaitCycle);
            }
            if let Some(next) = self.waits.get(id)
                && seen.insert(id)
            {
                stack.extend(next.keys().map(String::as_str));
            }
        }
        *self
            .waits
            .entry(observer.to_owned())
            .or_default()
            .entry(target.to_owned())
            .or_default() += 1;
        Ok(status)
    }

    pub fn release_wait(&mut self, observer: &str, target: &str) {
        if let Some(targets) = self.waits.get_mut(observer) {
            if let Some(n) = targets.get_mut(target) {
                *n -= 1;
                if *n == 0 {
                    targets.remove(target);
                }
            }
            if targets.is_empty() {
                self.waits.remove(observer);
            }
        }
    }

    /// Cancel the task and attached descendants only; never rewrite terminal state.
    pub fn stop(&mut self, task_id: &str, requester_session_id: &str) -> Result<Settlement, Error> {
        let (owner, status) = {
            let task = self.tasks.get(task_id).ok_or(Error::Unknown)?;
            (task.requester.clone(), task.status)
        };
        if owner != requester_session_id {
            return Err(Error::Forbidden);
        }
        if status.is_terminal() {
            return Ok(Settlement {
                status,
                cancelled: Vec::new(),
            });
        }
        let mut cancelled = vec![task_id.to_owned()];
        cancelled.extend(self.retire(task_id, Status::Cancelled));
        self.prune_terminal();
        Ok(Settlement {
            status: Status::Cancelled,
            cancelled,
        })
    }

    /// Mark live work terminal, drop its edges and cancel attached descendants.
    fn retire(&mut self, task_id: &str, status: Status) -> Vec<String> {
        if let Some(task) = self.tasks.get_mut(task_id) {
            task.status = status;
        }
        self.terminal.push_back(task_id.to_owned());
        self.drop_edges(task_id);
        let mut cancelled = Vec::new();
        self.cancel_attached(task_id, &mut cancelled);
        cancelled
    }

    fn cancel_attached(&mut self, parent_id: &str, cancelled: &mut Vec<String>) {
        let children: Vec<String> = self
            .tasks
            .iter()
            .filter(|(id, child)| {
                id.as_str() != parent_id
                    && child.attached
                    && child.parent.as_deref() == Some(parent_id)
                    && !child.status.is_terminal()
            })
            .map(|(id, _)| id.clone())
            .collect();
        for child in children {
            if let Some(task) = self.tasks.get_mut(&child) {
                task.status = Status::Cancelled;
            }
            cancelled.push(child.clone());
            self.terminal.push_back(child.clone());
            self.drop_edges(&child);
            self.cancel_attached(&child, cancelled);
        }
    }

    /// Evict only oldest terminal records; active work and provenance stay.
    fn prune_terminal(&mut self) {
        while self.terminal.len() > TERMINAL_LIMIT {
            if let Some(id) = self.terminal.pop_front()
                && self
                    .tasks
                    .get(&id)
                    .is_some_and(|task| task.status.is_terminal())
            {
                self.tasks.remove(&id);
            }
        }
    }

    fn drop_edges(&mut self, task_id: &str) {
        self.waits.remove(task_id);
        self.waits.retain(|_, targets| {
            targets.remove(task_id);
            !targets.is_empty()
        });
    }

    pub fn get(&self, task_id: &str) -> Option<TaskInfo> {
        let task = self.tasks.get(task_id)?;
        let mut waiting_for: Vec<String> = self
            .waits
            .get(task_id)
            .map(|targets| targets.keys().cloned().collect())
            .unwrap_or_default();
        waiting_for.sort();
        Some(TaskInfo {
            task_id: task_id.to_owned(),
            requester_session_id: task.requester.clone(),
            session_id: task.session.clone(),
            parent_task_id: task.parent.clone(),
            attached: task.attached,
            status: task.status,
            waiting_for,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn reg(g: &mut TaskGraph, id: &str, parent: Option<&str>, attached: bool) -> Result<(), Error> {
        g.register(id, "s1", id, parent, attached)
    }

    fn seeded() -> TaskGraph {
        let mut g = TaskGraph::new();
        for (id, parent, attached) in [
            ("parent", None, false),
            ("attached", Some("parent"), true),
            ("background", Some("parent"), false),
            ("grandchild", Some("attached"), true),
        ] {
            reg(&mut g, id, parent, attached).unwrap();
        }
        g
    }

    fn wait(g: &mut TaskGraph, observer: &str, target: &str) -> Result<Status, Error> {
        g.wait(Some(observer), target, "s1")
    }

    #[test]
    fn waits_are_observations_and_deadlocks_are_rejected() {
        let mut g = seeded();
        assert_eq!(wait(&mut g, "parent", "parent"), Err(Error::SelfWait));
        assert_eq!(wait(&mut g, "parent", "attached"), Ok(Status::Queued));
        assert_eq!(wait(&mut g, "parent", "attached"), Ok(Status::Queued));
        g.release_wait("parent", "attached");
        assert_eq!(wait(&mut g, "attached", "parent"), Err(Error::WaitCycle));
        assert_eq!(
            g.wait(Some("parent"), "background", "s2"),
            Err(Error::Forbidden)
        );
        reg(&mut g, "other", None, false).unwrap();
        assert_eq!(g.wait(Some("other"), "parent", "s2"), Err(Error::Forbidden));
        g.register("same", "s1", "attached", None, false).unwrap();
        assert_eq!(
            g.wait(Some("same"), "attached", "s1"),
            Err(Error::SameSession)
        );
        g.release_wait("parent", "attached");
        assert!(g.get("parent").unwrap().waiting_for.is_empty());
        assert_eq!(g.get("attached").unwrap().status, Status::Queued);
        g.finish("background", Status::Failed).unwrap();
        assert_eq!(wait(&mut g, "parent", "background"), Ok(Status::Failed));
    }

    #[test]
    fn stop_and_finish_close_only_attached_work_and_keep_terminal() {
        let mut g = seeded();
        for id in ["parent", "attached", "background", "grandchild"] {
            assert!(g.start(id).unwrap());
        }
        let stopped = g.stop("parent", "s1").unwrap();
        assert_eq!(stopped.status, Status::Cancelled);
        let mut cancelled = stopped.cancelled;
        cancelled.sort();
        assert_eq!(cancelled, ["attached", "grandchild", "parent"]);
        assert_eq!(g.get("background").unwrap().status, Status::Running);
        assert!(!g.start("parent").unwrap());
        g.finish("background", Status::Succeeded).unwrap();
        let late = g.stop("background", "s1").unwrap();
        assert_eq!((late.status, late.cancelled.len()), (Status::Succeeded, 0));
        assert_eq!(
            g.finish("background", Status::Failed).unwrap().status,
            Status::Succeeded
        );
        let mut g = seeded();
        let done = g.finish("parent", Status::Succeeded).unwrap();
        assert_eq!(done.cancelled, ["attached", "grandchild"]);
        assert_eq!(g.get("background").unwrap().status, Status::Queued);
        assert_eq!(g.get("attached").unwrap().status, Status::Cancelled);
    }

    #[test]
    fn registration_fixes_authority_and_bounds_terminal_records() {
        let mut g = seeded();
        assert_eq!(reg(&mut g, "attached", None, false), Err(Error::Duplicate));
        assert_eq!(
            reg(&mut g, "orphan", Some("missing"), true),
            Err(Error::BadParent)
        );
        assert_eq!(reg(&mut g, "no-parent", None, true), Err(Error::BadParent));
        assert_eq!(
            g.register("forged", "s2", "x", Some("parent"), false),
            Err(Error::Forbidden)
        );
        assert_eq!(g.stop("parent", "s2").map(|_| ()), Err(Error::Forbidden));
        let info = g.get("attached").unwrap();
        assert_eq!(
            (info.parent_task_id.as_deref(), info.attached),
            (Some("parent"), true)
        );
        g.finish("background", Status::Succeeded).unwrap();
        assert_eq!(
            reg(&mut g, "late", Some("background"), true),
            Err(Error::BadParent)
        );
        assert!(reg(&mut g, "late-bg", Some("background"), false).is_ok());
        assert_eq!(g.finish("attached", Status::Queued), Err(Error::BadStatus));
        assert_eq!(g.get("missing"), None);
        let mut g = TaskGraph::new();
        let ids: Vec<String> = (0..=TERMINAL_LIMIT).map(|i| format!("t{i}")).collect();
        for id in &ids {
            reg(&mut g, id, None, false).unwrap();
            g.start(id).unwrap();
            g.finish(id, Status::Succeeded).unwrap();
        }
        assert!(g.get(&ids[0]).is_none() && g.get(&ids[1]).is_some());
        reg(&mut g, "live", None, false).unwrap();
        g.start("live").unwrap();
        g.finish("live", Status::Failed).unwrap();
        assert!(g.get("live").is_some() && g.get(&ids[2]).is_some());
        assert!(g.get(&ids[TERMINAL_LIMIT]).is_some() && g.get(&ids[1]).is_none());
    }
}
