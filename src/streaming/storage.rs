//! A produced chunk enters the byte budget before the iterator can advance.
//! Simultaneous producer wakeups can race for the last bytes. In that case
//! keep one bounded anonymous spool per outstanding step until capacity returns.

use crate::budget::{ByteBudget, BytePermit, Full};
use axum::body::Bytes;
use pyo3::{prelude::*, pybacked::PyBackedBytes};
use std::{
    fs::File,
    io::{self, Read, Seek, Write},
    sync::Mutex,
};
use tokio::{runtime::Handle, task::JoinHandle};

#[derive(Clone)]
pub(crate) struct SpillBudget {
    bytes: ByteBudget,
    minimum: usize,
}

impl SpillBudget {
    pub(crate) fn new(bytes: usize) -> Self {
        Self {
            bytes: ByteBudget::new(bytes),
            minimum: bytes.div_ceil(64).max(4096).min(bytes),
        }
    }

    fn acquire(&self, len: usize) -> Option<BytePermit> {
        self.bytes.acquire(len.max(self.minimum)).ok()
    }
}

#[pyclass(frozen, module = "bessemer._native")]
pub(super) struct StreamAdmission {
    memory: ByteBudget,
    spill: SpillBudget,
    runtime: Handle,
}

impl StreamAdmission {
    pub fn new(memory: ByteBudget, spill: SpillBudget) -> Self {
        Self {
            memory,
            spill,
            runtime: Handle::current(),
        }
    }
}

#[pymethods]
impl StreamAdmission {
    fn store(&self, data: PyBackedBytes) -> Option<StoredChunk> {
        let len = data.len();
        let stored = match self.memory.acquire(len) {
            Ok(permit) => Stored::Memory(ByteBudget::own_reserved(data, permit)),
            Err(Full) => {
                let permit = self.spill.acquire(len)?;
                let file = self.runtime.spawn_blocking(move || {
                    let mut file = crate::platform::spool_file(&std::env::temp_dir(), "stream")?;
                    file.write_all(data.as_ref())?;
                    file.rewind()?;
                    Ok((file, permit))
                });
                Stored::Spool {
                    len,
                    file: Blocking(file),
                }
            }
        };
        Some(StoredChunk(Mutex::new(Some(stored))))
    }
}

#[pyclass(frozen, module = "bessemer._native")]
pub(super) struct StoredChunk(Mutex<Option<Stored>>);

impl StoredChunk {
    pub fn take(&self) -> Result<Stored, ()> {
        self.0.lock().unwrap().take().ok_or(())
    }
}

pub(super) struct Blocking<T>(JoinHandle<io::Result<T>>);

impl<T> Blocking<T> {
    async fn finish(mut self) -> io::Result<T> {
        (&mut self.0).await?
    }
}

impl<T> Drop for Blocking<T> {
    fn drop(&mut self) {
        self.0.abort();
    }
}

pub(super) enum Stored {
    Memory(Bytes),
    Spool {
        len: usize,
        file: Blocking<(File, BytePermit)>,
    },
}

impl Stored {
    pub async fn load(self, budget: &ByteBudget) -> io::Result<Bytes> {
        match self {
            Self::Memory(bytes) => Ok(bytes),
            Self::Spool { len, file } => {
                let (mut file, disk_permit) = file.finish().await?;
                let permit = budget
                    .wait(len)
                    .await
                    .map_err(|_| io::Error::other("response budget closed"))?;
                Blocking(tokio::task::spawn_blocking(move || {
                    let _disk_permit = disk_permit;
                    let mut data = vec![0; len];
                    file.read_exact(&mut data)?;
                    Ok(ByteBudget::own_reserved(data, permit))
                }))
                .finish()
                .await
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn small_spills_cannot_exhaust_file_descriptors() {
        let spill = SpillBudget::new(1024 * 1024);
        let slots: Vec<_> = (0..64).map(|_| spill.acquire(1).unwrap()).collect();
        assert!(spill.acquire(1).is_none());
        drop(slots);
        assert!(spill.acquire(1024 * 1024).is_some());
    }

    #[tokio::test]
    async fn simultaneous_production_uses_bounded_storage_and_resumes_after_transport_drop() {
        let memory = ByteBudget::new(4);
        let spill = SpillBudget::new(4);
        let admission = StreamAdmission::new(memory.clone(), spill.clone());
        let hold = memory.own(vec![1; 4]).unwrap();
        let data = || {
            Python::attach(|py| {
                pyo3::types::PyBytes::new(py, b"abcd")
                    .extract::<PyBackedBytes>()
                    .unwrap()
            })
        };
        let stored = admission.store(data()).unwrap().take().unwrap();
        assert_eq!(spill.bytes.available(), 0);
        assert!(admission.store(data()).is_none());
        let mut loading = Box::pin(stored.load(&memory));
        assert!(
            tokio::time::timeout(std::time::Duration::from_millis(20), &mut loading)
                .await
                .is_err()
        );
        drop(hold);
        let bytes = loading.await.unwrap();
        assert_eq!(&bytes[..], b"abcd");
        assert_eq!(memory.available(), 0);
        assert_eq!(spill.bytes.available(), 4);
        drop(bytes);
        assert_eq!(memory.available(), 4);
    }
}
