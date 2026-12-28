//! SessionLane's decision policy, not the separate 4:2:1 execution pool.
use crate::{OwnerId, TaskId};
use std::collections::VecDeque;

#[derive(Debug, Clone, Copy)]
pub(super) enum Kind {
    Fresh,
    Resume,
    Proactive,
}

#[derive(Debug, Default)]
pub(super) struct ReadyQueue {
    fresh: VecDeque<(OwnerId, VecDeque<TaskId>)>,
    resumes: VecDeque<TaskId>,
    proactive: VecDeque<TaskId>,
    last: Option<OwnerId>,
    burst: u8,
}

impl ReadyQueue {
    // One queue per owner; the number of owners is bounded by the lane limit.
    pub(super) fn push(&mut self, id: TaskId, owner: OwnerId, kind: Kind) {
        match kind {
            Kind::Resume => self.resumes.push_back(id),
            Kind::Proactive => self.proactive.push_back(id),
            Kind::Fresh => {
                if let Some((_, queue)) = self.fresh.iter_mut().find(|(o, _)| *o == owner) {
                    queue.push_back(id);
                } else {
                    self.fresh.push_back((owner, VecDeque::from([id])));
                }
            }
        }
    }

    pub(super) fn pop(&mut self) -> Option<TaskId> {
        // Count only arrivals granted while a resume is waiting. Earlier
        // foreground traffic must not put a newly resumed task first.
        if !self.resumes.is_empty() && (self.burst >= 2 || self.fresh.is_empty()) {
            self.burst = 0;
            return self.resumes.pop_front();
        }
        if self.fresh.is_empty() {
            return self.proactive.pop_front();
        }
        if self.fresh.len() > 1 && Some(self.fresh[0].0) == self.last {
            self.fresh.rotate_left(1);
        }
        let (owner, mut queue) = self.fresh.pop_front()?;
        let task = queue.pop_front().expect("empty owner queues are removed");
        if !queue.is_empty() {
            self.fresh.push_back((owner, queue));
        }
        self.last = Some(owner);
        self.burst = if self.resumes.is_empty() {
            0
        } else {
            self.burst + 1
        };
        Some(task)
    }

    pub(super) fn remove(&mut self, id: TaskId) {
        self.resumes.retain(|t| *t != id);
        self.proactive.retain(|t| *t != id);
        self.fresh.retain_mut(|(_, queue)| {
            queue.retain(|t| *t != id);
            !queue.is_empty()
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rotates_senders_even_if_last_owner_got_back_in_first() {
        let mut q = ReadyQueue::default();
        q.push(TaskId(1), OwnerId(1), Kind::Fresh);
        assert_eq!(q.pop(), Some(TaskId(1)));
        for (task, owner) in [(2, 1), (3, 1), (4, 2), (5, 3), (6, 2)] {
            q.push(TaskId(task), OwnerId(owner), Kind::Fresh);
        }
        for n in [4, 5, 2, 6, 3] {
            assert_eq!(q.pop(), Some(TaskId(n)));
        }
        assert!(q.pop().is_none());
    }

    #[test]
    fn cancelled_owner_is_not_a_ghost_and_resume_has_a_bound() {
        let mut q = ReadyQueue::default();
        for i in 1..=4 {
            q.push(TaskId(i), OwnerId(i), Kind::Fresh);
        }
        q.push(TaskId(5), OwnerId(4), Kind::Proactive);
        q.push(TaskId(6), OwnerId(3), Kind::Resume);
        q.remove(TaskId(2));
        q.push(TaskId(7), OwnerId(2), Kind::Fresh);
        for n in [1, 3, 6, 4, 7, 5] {
            assert_eq!(q.pop(), Some(TaskId(n)));
        }
        assert!(q.pop().is_none());
    }
}
