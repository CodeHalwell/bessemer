use std::{fs::File, io, os::fd::AsRawFd, sync::Arc, time::Duration};

use bessemer_ffi::accept_balance::Table;
use pyo3::prelude::*;
use tokio::time::Instant;

pub(crate) const ACCEPT_PAUSE: Duration = Duration::from_millis(1);
const BURST_PAUSES: u8 = 4;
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
            last_deferred: None,
            pauses_left: BURST_PAUSES,
        })
    }
}

pub(crate) struct OnlineWorker {
    worker: Worker,
    last_admission: Option<Instant>,
    last_deferred: Option<PeerLoad>,
    pauses_left: u8,
}

#[derive(PartialEq, Eq, Default, Clone, Copy)]
struct PeerLoad {
    online: usize,
    smallest: u32,
    total: u64,
}

impl OnlineWorker {
    /// Offer peers a brief turn during the initial burst of a connection pool.
    /// A peer that stays busy cannot repeatedly delay accepts. The per-burst
    /// budget also bounds the cost when peer counts change under sustained churn.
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
            self.pauses_left = BURST_PAUSES;
            self.last_deferred = None;
        }
        self.last_admission = Some(now);
        if self.pauses_left == 0 {
            return (connection, false);
        }
        let load = table.peers(slot).fold(
            PeerLoad {
                smallest: u32::MAX,
                ..PeerLoad::default()
            },
            |state, count| PeerLoad {
                online: state.online + 1,
                smallest: state.smallest.min(count),
                total: state.total + u64::from(count),
            },
        );
        if active <= load.smallest {
            self.last_deferred = None;
            return (connection, false);
        }
        if self.last_deferred == Some(load) {
            return (connection, false);
        }
        self.last_deferred = Some(load);
        self.pauses_left -= 1;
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
    fn a_stalled_peer_can_delay_only_one_accept() {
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
        let (first, pause) = worker.admit(now);
        assert!(pause);
        let (second, pause) = worker.admit(now);
        assert!(!pause);
        assert_eq!(table.peers(1).collect::<Vec<_>>(), [2]);

        // Draining makes the worker ineligible, even while its open
        // connections still hold leases.
        drop(worker);
        assert_eq!(table.peers(1).next(), None);
        drop((first, second, peer));
        assert!(table.register(0).is_ok());
    }

    #[test]
    fn a_burst_yields_at_most_four_turns_even_if_peers_stay_active() {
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
        for index in 0..(BURST_PAUSES + 1) {
            let (connection, pause) = worker.admit(now);
            assert_eq!(pause, index < BURST_PAUSES);
            held.push(connection);
            held.push(worker.admit(now).0); // Stay ahead of the peer.
            held.push(peer.admit(now).0);
        }
        assert!(worker.admit(now + BURST_IDLE).1);
    }
}
