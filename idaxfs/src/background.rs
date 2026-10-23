//! Bounded, single-flight shared-page preparation. Waiters never execute jobs
//! and hold neither the queue mutex nor filesystem/catalog locks while waiting.
use crate::{
    repository::{ViewHandle, ViewRepository},
    shared_pages::{PageHandle, SharedPageStore},
    sources::PagePreparer,
    view::ViewIndex,
};
use anyhow::{bail, ensure, Result};
use std::{
    collections::{BTreeMap, VecDeque},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Condvar, Mutex, Weak,
    },
    thread::{self, JoinHandle},
    time::Duration,
};

type Outcome = std::result::Result<Arc<PageHandle>, String>;
struct Job {
    key: String,
    view: ViewIndex,
    // Pins just this page's contributors while queued/running, not every layer
    // in the caller's view. The completed PageHandle owns the output lease.
    sources: Mutex<Option<ViewHandle>>,
    users: AtomicUsize,
    result: Mutex<Option<Outcome>>,
    done: Condvar,
}
struct State {
    jobs: BTreeMap<String, Weak<Job>>,
    pending: VecDeque<Arc<Job>>,
    outstanding: usize,
    submitted: u64,
    completed: u64,
    canceled: u64,
    stop: bool,
}
struct Queue {
    state: Mutex<State>,
    ready: Condvar,
    capacity: usize,
    store: SharedPageStore,
}
#[derive(Debug, Clone, Copy)]
pub struct QueueStats {
    pub outstanding: usize,
    pub submitted: u64,
    pub completed: u64,
    pub canceled: u64,
}
pub struct PreparationQueue {
    queue: Arc<Queue>,
    workers: Vec<JoinHandle<()>>,
}
pub struct Ticket {
    job: Arc<Job>,
    queue: Weak<Queue>,
    pub generation: u64,
}
impl Ticket {
    pub fn key(&self) -> &str {
        &self.job.key
    }
    pub fn poll(&self) -> Option<Outcome> {
        self.job.result.lock().unwrap().clone()
    }
    pub fn wait(&self, timeout: Duration) -> Result<Arc<PageHandle>> {
        let result = self.job.result.lock().unwrap();
        let (result, _) = self
            .job
            .done
            .wait_timeout_while(result, timeout, |r| r.is_none())
            .unwrap();
        match result.as_ref() {
            Some(Ok(handle)) => Ok(handle.clone()),
            Some(Err(error)) => bail!("{error}"),
            None => bail!("preparation wait timed out"),
        }
    }
    /// Dropping one ticket cancels only that consumer. An in-flight immutable
    /// read may finish for other readers; it can never install an instance page.
    pub fn cancel(self) {}
}
impl Drop for Ticket {
    fn drop(&mut self) {
        if let Some(queue) = self.queue.upgrade() {
            let mut state = queue.state.lock().unwrap();
            // Joining a job and removing its last queued consumer share this
            // lock. Otherwise submit could revive the job just before removal.
            if self.job.users.fetch_sub(1, Ordering::AcqRel) != 1 {
                return;
            }
            if let Some(index) = state
                .pending
                .iter()
                .position(|job| Arc::ptr_eq(job, &self.job))
            {
                state.pending.remove(index);
                state.jobs.remove(&self.job.key);
                state.outstanding -= 1;
                state.canceled += 1;
                state.completed += 1;
                self.job.sources.lock().unwrap().take();
                *self.job.result.lock().unwrap() = Some(Err("preparation canceled".into()));
                self.job.done.notify_all();
            }
        } else {
            self.job.users.fetch_sub(1, Ordering::AcqRel);
        }
    }
}
impl PreparationQueue {
    pub fn new(store: SharedPageStore, workers: usize, capacity: usize) -> Result<Self> {
        ensure!(workers > 0 && capacity >= workers, "invalid queue limits");
        let queue = Arc::new(Queue {
            state: Mutex::new(State {
                jobs: BTreeMap::new(),
                pending: VecDeque::new(),
                outstanding: 0,
                submitted: 0,
                completed: 0,
                canceled: 0,
                stop: false,
            }),
            ready: Condvar::new(),
            capacity,
            store,
        });
        let workers = (0..workers)
            .map(|_| {
                let queue = queue.clone();
                thread::spawn(move || worker(queue))
            })
            .collect();
        Ok(Self { queue, workers })
    }
    pub fn submit(&self, view: &ViewIndex, offset: u64, generation: u64) -> Result<Ticket> {
        ensure!(generation > 0, "invalid request generation");
        let (key, page) = PagePreparer::request_page(view, offset)?;
        let mut state = self.queue.state.lock().unwrap();
        state.jobs.retain(|_, job| job.strong_count() > 0);
        if let Some(job) = state.jobs.get(&key).and_then(Weak::upgrade) {
            job.users.fetch_add(1, Ordering::AcqRel);
            return Ok(Ticket {
                job,
                queue: Arc::downgrade(&self.queue),
                generation,
            });
        }
        ensure!(
            !state.stop && state.outstanding < self.queue.capacity,
            "preparation queue full or stopped"
        );
        // Pinning opens metadata only; all slow source I/O is in workers.
        let sources =
            ViewRepository::new(self.queue.store.preparer().catalog().clone())?.pin(&page)?;
        let job = Arc::new(Job {
            key: key.clone(),
            view: page,
            sources: Mutex::new(Some(sources)),
            users: AtomicUsize::new(1),
            result: Mutex::new(None),
            done: Condvar::new(),
        });
        state.jobs.insert(key, Arc::downgrade(&job));
        state.pending.push_back(job.clone());
        state.outstanding += 1;
        state.submitted += 1;
        self.queue.ready.notify_one();
        Ok(Ticket {
            job,
            queue: Arc::downgrade(&self.queue),
            generation,
        })
    }
    pub fn stats(&self) -> QueueStats {
        let s = self.queue.state.lock().unwrap();
        QueueStats {
            outstanding: s.outstanding,
            submitted: s.submitted,
            completed: s.completed,
            canceled: s.canceled,
        }
    }
}
fn worker(queue: Arc<Queue>) {
    loop {
        let job = {
            let mut state = queue.state.lock().unwrap();
            while state.pending.is_empty() && !state.stop {
                state = queue.ready.wait(state).unwrap();
            }
            if state.pending.is_empty() {
                return;
            }
            state.pending.pop_front().unwrap()
        };
        // Dequeue commits the job to execution. It may acquire new consumers
        // after losing its last ticket, so cancellation cannot publish a
        // failure here based on a transient zero-consumer observation.
        let result = queue
            .store
            .acquire_view(&job.view, 0)
            .map(Arc::new)
            .map_err(|e| format!("{e:#}"));
        job.sources.lock().unwrap().take();
        {
            let mut state = queue.state.lock().unwrap();
            // Keep successful single-flight results, but never cache a
            // transient failure under the source identity. Old consumers
            // retain their own error while a new request can retry.
            if result.is_err() {
                state.jobs.remove(&job.key);
            }
            state.outstanding -= 1;
            state.completed += 1;
            *job.result.lock().unwrap() = Some(result);
        }
        job.done.notify_all();
    }
}
impl Drop for PreparationQueue {
    fn drop(&mut self) {
        self.queue.state.lock().unwrap().stop = true;
        self.queue.ready.notify_all();
        // Sources must implement finite I/O timeouts; no thread cancellation or
        // detached background writer can outlive this queue's owner.
        for worker in self.workers.drain(..) {
            let _ = worker.join();
        }
    }
}
