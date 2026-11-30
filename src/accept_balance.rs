use std::{fs::File, io, os::fd::AsRawFd, sync::Arc, time::Duration};

use bessemer_ffi::accept_balance::Table;
use pyo3::prelude::*;
use tokio::time::Instant;

pub(crate) const ACCEPT_PAUSE: Duration = Duration::from_millis(1);
const INITIAL_BURST_PAUSES: u32 = 4;
const MAX_BURST_PAUSES: u32 = 32;
const BURST_IDLE: Duration = Duration::from_millis(25);

/// Owns the sealed table and its descriptor in the supervisor.
#[pyclass(frozen, name = "_AcceptBalance", module = "bessemer._native")]
pub(crate) struct AcceptBalance {
    file: File,
    table: Table,
}

#[pymethods]
impl AcceptBalance {
    #[new]
    fn new(slots: usize) -> PyResult<Self> {
        let (file, table) = Table::create(slots)?;
        Ok(Self { file, table })
    }

    #[getter]
    fn fd(&self) -> i32 {
        self.file.as_raw_fd()
    }

    /// The supervisor clears a record once its owner is reaped.
    fn clear_slot(&self, slot: usize) -> PyResult<()> {
        self.table.clear_slot(slot)?;
        Ok(())
    }
}

pub(crate) struct Worker {
    table: Arc<Table>,
    slot: usize,
}

impl Worker {
    pub(crate) fn inherited(fd: i64, slot: usize) -> io::Result<Self> {
        Ok(Self {
            table: Arc::new(Table::inherited(fd, slot)?),
            slot,
        })
    }

    pub(crate) fn register(self) -> io::Result<OnlineWorker> {
        self.table.register(self.slot)?;
        Ok(OnlineWorker {
            worker: self,
            last_admission: None,
            pauses: 0,
            minimum_at_start: u32::MAX,
        })
    }
}

pub(crate) struct OnlineWorker {
    worker: Worker,
    last_admission: Option<Instant>,
    pauses: u32,
    minimum_at_start: u32,
}

impl OnlineWorker {
    /// Offer peers a brief turn during the initial burst of a connection pool.
    /// Start with four turns. Extra turns require growth in the smallest
    /// peer's active pool, so a peer that cannot accept keeps the wait bounded.
    pub(crate) fn admit(&mut self, now: Instant) -> (Connection, bool) {
        let table = &self.worker.table;
        let slot = self.worker.slot;
        let active = table.add_connection(slot);
        let connection = Connection {
            table: table.clone(),
            slot,
        };
        if self
            .last_admission
            .is_none_or(|last| now - last >= BURST_IDLE)
        {
            self.pauses = 0;
            self.minimum_at_start = u32::MAX;
        }
        self.last_admission = Some(now);
        if self.pauses == MAX_BURST_PAUSES {
            return (connection, false);
        }
        let Some(minimum) = table.peers(slot).min() else {
            return (connection, false);
        };
        self.minimum_at_start = self.minimum_at_start.min(minimum);
        let growth = minimum - self.minimum_at_start;
        let budget = (INITIAL_BURST_PAUSES + growth).min(MAX_BURST_PAUSES);
        let slack = (minimum / 8).min(4);
        if self.pauses >= budget || active <= minimum + slack {
            return (connection, false);
        }
        self.pauses += 1;
        (connection, true)
    }
}

impl Drop for OnlineWorker {
    fn drop(&mut self) {
        self.worker.table.deregister(self.worker.slot);
    }
}

/// Retained by the same Arc that owns the native connection permit.
pub(crate) struct Connection {
    table: Arc<Table>,
    slot: usize,
}

impl Drop for Connection {
    fn drop(&mut self) {
        self.table.remove_connection(self.slot);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_stalled_peer_cannot_repeat_delays_after_the_burst_budget() {
        let (fd, table) = Table::create(4).unwrap();
        let mut worker = Worker::inherited(fd.as_raw_fd().into(), 0)
            .unwrap()
            .register()
            .unwrap();
        let peer = Worker::inherited(fd.as_raw_fd().into(), 1)
            .unwrap()
            .register()
            .unwrap();
        let now = Instant::now();
        let held: Vec<_> = (0..=INITIAL_BURST_PAUSES)
            .map(|index| {
                let (connection, pause) = worker.admit(now);
                assert_eq!(pause, index < INITIAL_BURST_PAUSES);
                connection
            })
            .collect();
        assert_eq!(
            table.peers(1).collect::<Vec<_>>(),
            [INITIAL_BURST_PAUSES + 1]
        );

        // Draining makes the worker ineligible, even while its open
        // connections still hold leases.
        drop(worker);
        assert_eq!(table.peers(1).next(), None);
        drop((held, peer));
        assert!(table.register(0).is_ok());
    }

    #[test]
    fn peer_progress_earns_more_pauses_with_slack_for_larger_pools() {
        let (fd, _table) = Table::create(4).unwrap();
        let mut worker = Worker::inherited(fd.as_raw_fd().into(), 0)
            .unwrap()
            .register()
            .unwrap();
        let mut peer = Worker::inherited(fd.as_raw_fd().into(), 1)
            .unwrap()
            .register()
            .unwrap();
        let now = Instant::now();
        let mut held = Vec::new();
        for _ in 0..8 {
            let (connection, pause) = worker.admit(now);
            assert!(pause);
            held.push(connection);
            let (connection, pause) = peer.admit(now);
            assert!(!pause);
            held.push(connection);
        }
        // At eight peer connections, one extra is allowed without a turn.
        let (connection, pause) = worker.admit(now);
        assert!(!pause);
        held.push(connection);
        assert!(worker.admit(now).1);
    }

    #[test]
    fn a_burst_has_a_fixed_pause_ceiling_and_idle_restores_the_budget() {
        let (fd, _table) = Table::create(4).unwrap();
        let mut worker = Worker::inherited(fd.as_raw_fd().into(), 0)
            .unwrap()
            .register()
            .unwrap();
        let mut peer = Worker::inherited(fd.as_raw_fd().into(), 1)
            .unwrap()
            .register()
            .unwrap();
        let now = Instant::now();
        let mut held = Vec::new();
        for _ in 0..MAX_BURST_PAUSES {
            held.push(worker.admit(now).0);
            held.push(worker.admit(now).0);
            held.push(peer.admit(now).0);
        }
        assert_eq!(worker.pauses, MAX_BURST_PAUSES);
        assert!(!worker.admit(now).1);
        assert!(worker.admit(now + BURST_IDLE).1);
    }
}
