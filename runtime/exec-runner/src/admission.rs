//! One application-owned admission pool. No OS probing under the state lock.
use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use nahida_exec_supervisor::{host_available_bytes, process_gone, tree_rss};
use serde::Serialize;
use tokio::sync::{Notify, watch};

use crate::{Config, Report};

const CLASSES: [usize; 7] = [0, 1, 0, 2, 0, 1, 0];

type Id = u64;
type Watch = Vec<(u32, f64)>;

#[derive(Default)]
struct Queue {
    lanes: [VecDeque<(String, VecDeque<Id>)>; 3],
    cursor: usize,
    len: usize,
}

impl Queue {
    fn owner_len(&self, owner: &str) -> usize {
        self.lanes
            .iter()
            .flatten()
            .filter(|(o, _)| o == owner)
            .map(|(_, ids)| ids.len())
            .sum()
    }

    fn push(&mut self, class: usize, owner: String, id: Id) {
        let lane = &mut self.lanes[class];
        if let Some((_, ids)) = lane.iter_mut().find(|(o, _)| *o == owner) {
            ids.push_back(id);
        } else {
            lane.push_back((owner, VecDeque::from([id])));
        }
        self.len += 1;
    }

    fn head(&self) -> Option<(usize, Id)> {
        (self.cursor..self.cursor + CLASSES.len()).find_map(|index| {
            let at = index % CLASSES.len();
            Some((at, *self.lanes[CLASSES[at]].front()?.1.front()?))
        })
    }

    fn grant(&mut self, index: usize) {
        let lane = &mut self.lanes[CLASSES[index]];
        let (owner, mut ids) = lane.pop_front().expect("selected lane");
        ids.pop_front();
        if !ids.is_empty() {
            lane.push_back((owner, ids));
        }
        self.len -= 1;
        self.cursor = (index + 1) % CLASSES.len();
    }

    fn remove(&mut self, id: Id) {
        for lane in &mut self.lanes {
            for (_, ids) in lane.iter_mut() {
                if let Some(i) = ids.iter().position(|x| *x == id) {
                    ids.remove(i);
                    self.len -= 1;
                    lane.retain(|(_, ids)| !ids.is_empty());
                    return;
                }
            }
        }
    }
}

#[derive(Default)]
struct State {
    next: Id,
    generation: u64,
    closed: bool,
    queue: Queue,
    pending: HashMap<Id, watch::Sender<bool>>,
    running: HashMap<Id, Option<u32>>,
    isolated: HashMap<Id, Watch>,
    pressure: bool,
}

#[derive(Debug, Serialize)]
pub struct Snapshot {
    pub capacity: usize,
    pub running: usize,
    pub quarantined: usize,
    pub queued: usize,
}

pub(crate) struct Pool {
    state: Mutex<State>,
    changed: Notify,
    pub(crate) config: Config,
}

pub(crate) struct Ticket {
    pool: Arc<Pool>,
    id: Id,
    pub(crate) stop: watch::Receiver<bool>,
    dispatched: Arc<AtomicBool>,
    settled: bool,
}

/// The sender is synchronously visible to a submitter, even before a queued
/// future gets its first poll. Dropping the observer requests bounded teardown.
pub struct Cancellation(watch::Sender<bool>, Arc<AtomicBool>);

impl Cancellation {
    pub(crate) fn idle() -> Self {
        Self(watch::channel(false).0, Arc::default())
    }

    pub fn dispatched(&self) -> bool {
        self.1.load(Ordering::Acquire)
    }

    pub fn cancel(&self) {
        self.0.send_replace(true);
    }
}

impl Drop for Cancellation {
    fn drop(&mut self) {
        self.cancel();
    }
}

impl Pool {
    pub fn new(config: Config) -> Arc<Self> {
        Arc::new(Self {
            state: Mutex::default(),
            changed: Notify::new(),
            config,
        })
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn snapshot(&self) -> Snapshot {
        let s = self.lock();
        Snapshot {
            capacity: self.config.max_concurrency,
            running: s.running.len(),
            queued: s.queue.len,
            quarantined: s.isolated.len(),
        }
    }

    pub fn close(&self) {
        let mut s = self.lock();
        s.closed = true;
        for tx in s.pending.values() {
            tx.send_replace(true);
        }
    }

    pub async fn drained(&self) {
        loop {
            let change = self.changed.notified();
            if self.lock().pending.is_empty() {
                return;
            }
            change.await;
        }
    }

    pub fn register(
        self: &Arc<Self>,
        owner: String,
        class: usize,
    ) -> Result<(Cancellation, Ticket), &'static str> {
        let mut s = self.lock();
        if s.closed {
            return Err("execution_unavailable");
        }
        if s.queue.len >= self.config.max_queued
            || s.queue.owner_len(&owner) >= self.config.max_queued_per_owner
        {
            return Err("queue_full");
        }
        let id = s.next;
        s.next += 1;
        let (tx, stop) = watch::channel(false);
        s.queue.push(class, owner, id);
        s.pending.insert(id, tx.clone());
        let dispatched = Arc::new(AtomicBool::new(false));
        drop(s);
        self.changed.notify_waiters();
        Ok((
            Cancellation(tx, dispatched.clone()),
            Ticket {
                pool: self.clone(),
                id,
                stop,
                dispatched,
                settled: false,
            },
        ))
    }

    async fn recheck(&self) {
        let checkable: Vec<(Id, Watch)> = self
            .lock()
            .isolated
            .iter()
            .filter(|(_, watch)| !watch.is_empty())
            .map(|(&id, watch)| (id, watch.clone()))
            .collect();
        if checkable.is_empty() {
            return;
        }
        let gone = tokio::task::spawn_blocking(move || {
            checkable
                .into_iter()
                .filter_map(|(id, watch)| {
                    watch
                        .iter()
                        .all(|&(pid, t)| process_gone(pid, t))
                        .then_some(id)
                })
                .collect::<Vec<_>>()
        })
        .await
        .unwrap_or_default();
        if gone.is_empty() {
            return;
        }
        let mut removed = false;
        {
            let mut s = self.lock();
            for id in gone {
                if s.isolated.remove(&id).is_some() {
                    s.generation += 1;
                    removed = true;
                }
            }
        }
        if removed {
            self.changed.notify_waiters();
        }
    }
}

fn memory_available(
    startup: u64,
    reserve: u64,
    active: usize,
    available: u64,
    rss: impl Iterator<Item = u64>,
) -> bool {
    let Some(headroom) = available
        .checked_sub(reserve)
        .and_then(|v| v.checked_sub(startup))
    else {
        return false;
    };
    let mut outstanding = startup.saturating_mul(active as u64);
    if outstanding <= headroom {
        return true;
    }
    for bytes in rss {
        outstanding = outstanding.saturating_sub(startup.min(bytes));
        if outstanding <= headroom {
            return true;
        }
    }
    false
}

impl Ticket {
    /// Linearize dispatch against cancellation before the first pipe write.
    pub fn begin_dispatch(&self) -> bool {
        let stop = self.stop.borrow();
        if *stop {
            return false;
        }
        !self.dispatched.swap(true, Ordering::AcqRel)
    }

    pub fn set_pid(&self, pid: Option<u32>) {
        if let Some(slot) = self.pool.lock().running.get_mut(&self.id) {
            *slot = pid;
        }
    }

    async fn try_grant(&self) -> Result<bool, &'static str> {
        let cfg = &self.pool.config;
        let (active, generation, pids) = {
            let mut s = self.pool.lock();
            if s.isolated.len() >= cfg.max_concurrency {
                return Err("execution_unavailable");
            }
            let active = s.running.len() + s.isolated.len();
            if active >= cfg.max_concurrency {
                s.pressure = false;
                return Ok(false);
            }
            if !matches!(s.queue.head(), Some((_, id)) if id == self.id) {
                return Ok(false);
            }
            (
                active,
                s.generation,
                s.running.values().flatten().copied().collect::<Vec<_>>(),
            )
        };
        let reserve = cfg.limits.reserve_bytes;
        let startup = cfg.startup_bytes;
        let permitted = if reserve == 0 {
            true
        } else {
            tokio::task::spawn_blocking(move || {
                host_available_bytes().is_ok_and(|available| {
                    memory_available(
                        startup,
                        reserve,
                        active,
                        available,
                        pids.into_iter().map(tree_rss),
                    )
                })
            })
            .await
            .unwrap_or(false)
        };
        if *self.stop.borrow() {
            return Err("parent_disconnected");
        }
        let mut s = self.pool.lock();
        // A different class may have acquired the slot during OS observation.
        if s.generation != generation {
            return Ok(false);
        }
        let Some((index, id)) = s.queue.head() else {
            return Ok(false);
        };
        if id != self.id {
            return Ok(false);
        }
        s.pressure = !permitted;
        if !permitted {
            return Ok(false);
        }
        s.queue.grant(index);
        s.running.insert(id, None);
        s.generation += 1;
        drop(s);
        self.pool.changed.notify_waiters();
        Ok(true)
    }

    pub async fn acquire(&mut self, since: Instant, budget: Duration) -> Result<(), &'static str> {
        self.pool.recheck().await;
        loop {
            let changed = self.pool.changed.notified();
            if *self.stop.borrow() {
                return Err("parent_disconnected");
            }
            let left = budget.saturating_sub(since.elapsed());
            if left.is_zero() {
                return Err(if self.pool.lock().pressure {
                    "host_memory_pressure"
                } else {
                    "queue_timeout"
                });
            }
            if self.try_grant().await? {
                return Ok(());
            }
            tokio::select! {
                _ = self.stop.changed() => return Err("parent_disconnected"),
                _ = changed => {},
                _ = tokio::time::sleep(left.min(Duration::from_millis(250))) => self.pool.recheck().await,
            }
        }
    }

    /// Consuming ownership prevents both a release and a quarantine.
    pub fn finish(mut self, report: &Report) {
        self.retire(report.quarantine, report.watch());
        self.settled = true;
    }

    fn retire(&self, quarantine: bool, watch: Watch) {
        let mut s = self.pool.lock();
        s.pressure = false;
        if s.running.remove(&self.id).is_some() {
            s.generation += 1;
            if quarantine {
                s.isolated.insert(self.id, watch);
            }
        } else {
            s.queue.remove(self.id);
        }
        s.pending.remove(&self.id);
        drop(s);
        self.pool.changed.notify_waiters();
    }
}

impl Drop for Ticket {
    fn drop(&mut self) {
        // An abandoned future cannot assert that a command has exited.
        if !self.settled {
            self.retire(true, Vec::new());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pool() -> Arc<Pool> {
        Pool::new(
            serde_json::from_value(serde_json::json!({
                "supervisor":["fixture"],
                "limits":{"memory_bytes":1024,"reserve_bytes":0,"interval":0.1,
                          "output_bytes":64,"max_processes":1},
                "max_concurrency":1,"max_queued":2,"max_queued_per_owner":1,
                "startup_bytes":64,"queue_timeout_seconds":2.0,
                "default_timeout_seconds":1.0,"max_timeout_seconds":2.0
            }))
            .unwrap(),
        )
    }

    #[tokio::test]
    async fn cancel_between_grant_and_write_does_not_consume_the_last_slot() {
        let pool = pool();
        let (cancel, mut ticket) = pool.register("a".into(), 0).unwrap();
        ticket
            .acquire(Instant::now(), Duration::from_secs(1))
            .await
            .unwrap();
        cancel.cancel();
        assert!(!ticket.begin_dispatch());
        assert!(!cancel.dispatched());
        ticket.finish(&Report::local("parent_disconnected", ""));
        assert_eq!(pool.snapshot().running, 0);
        assert_eq!(pool.snapshot().quarantined, 0);
    }

    #[tokio::test]
    async fn a_lost_worker_keeps_its_lease_and_fails_queued_work() {
        let pool = pool();
        let (cancel, mut first) = pool.register("a".into(), 0).unwrap();
        first
            .acquire(Instant::now(), Duration::from_secs(1))
            .await
            .unwrap();
        assert!(first.begin_dispatch());
        assert!(cancel.dispatched());
        assert!(!first.begin_dispatch());
        let (_second, mut waiter) = pool.register("b".into(), 1).unwrap();
        assert!(pool.register("b".into(), 0).is_err());
        drop(first);
        assert_eq!(
            waiter.acquire(Instant::now(), Duration::from_secs(1)).await,
            Err("execution_unavailable")
        );
        drop(waiter);
        assert_eq!(pool.snapshot().quarantined, 1);
        assert_eq!(pool.snapshot().queued, 0);
        pool.close();
        pool.drained().await;
        assert!(pool.register("c".into(), 2).is_err());
    }

    #[test]
    fn service_weights_and_owner_rotation() {
        let mut q = Queue::default();
        for class in 0..3 {
            for id in 0..8 {
                q.push(class, "owner".into(), class as u64 * 10 + id);
            }
        }
        let mut order = Vec::new();
        for _ in 0..7 {
            let (ix, id) = q.head().unwrap();
            order.push(id / 10);
            q.grant(ix);
        }
        assert_eq!(order, [0, 1, 0, 2, 0, 1, 0]);
        let mut q = Queue::default();
        for (n, owner) in ["hot", "hot", "cancel", "other"].iter().enumerate() {
            q.push(0, owner.to_string(), n as u64);
        }
        q.remove(2);
        for id in [0, 3, 1] {
            let (ix, next) = q.head().unwrap();
            assert_eq!(next, id);
            q.grant(ix);
        }
    }

    #[test]
    fn reservations_count_new_grants_and_bound_each_rss_credit() {
        assert!(memory_available(64, 128, 1, 208, [48].into_iter()));
        assert!(!memory_available(64, 128, 1, 207, [48].into_iter()));
        assert!(!memory_available(64, 128, 2, 208, [1024].into_iter()));
        assert!(!memory_available(64, 128, 0, 191, [].into_iter()));
    }
}
