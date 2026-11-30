//! Linux process-shared connection counters for the inherited listener.
use std::{
    fs::File,
    io,
    mem::size_of,
    os::fd::{AsRawFd, FromRawFd, OwnedFd},
    ptr::NonNull,
    sync::atomic::{AtomicU32, Ordering},
};

use crate::{RawHandle, duplicate, invalid};

const MAX_SLOTS: usize = 512;
const ONLINE: u32 = 1 << 31;
const COUNT: u32 = !ONLINE;
const SIZE_SEALS: libc::c_int = libc::F_SEAL_SHRINK | libc::F_SEAL_GROW | libc::F_SEAL_SEAL;

// Keep separate workers' writes off one another's cache lines.
#[repr(C, align(64))]
struct Record(AtomicU32);

pub struct Table {
    start: NonNull<Record>,
    slots: usize,
}

// SAFETY: a Table owns its mapping and exposes only atomic record access.
unsafe impl Send for Table {}
// SAFETY: all record accesses, including accesses by another process, are atomic.
unsafe impl Sync for Table {}

impl Table {
    pub fn create(slots: usize) -> io::Result<(File, Self)> {
        if !(2..=MAX_SLOTS).contains(&slots) {
            return Err(invalid("connection balance slot count out of range"));
        }
        // SAFETY: the name is a terminated static C string. The call returns a
        // unique descriptor on success without reading any other memory.
        let fd = unsafe {
            libc::memfd_create(
                c"bessemer-accept-balance".as_ptr(),
                libc::MFD_CLOEXEC | libc::MFD_ALLOW_SEALING,
            )
        };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: a successful memfd_create returns a descriptor owned here.
        let file = File::from(unsafe { OwnedFd::from_raw_fd(fd) });
        file.set_len((slots * size_of::<Record>()) as u64)?;
        // SAFETY: fcntl reads no memory for this command. Seals prevent every
        // process from truncating the live mapping or changing its dimensions.
        if unsafe { libc::fcntl(fd, libc::F_ADD_SEALS, SIZE_SEALS) } == -1 {
            return Err(io::Error::last_os_error());
        }
        Ok((file, Self::map(fd, slots)?))
    }

    pub fn inherited(fd: RawHandle, slot: usize) -> io::Result<Self> {
        let file = File::from(duplicate(fd)?);
        // SAFETY: fcntl reads no memory for this command. Validate seals
        // before inspecting length so it cannot change during or after mapping.
        let seals = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GET_SEALS) };
        if seals == -1 || seals & SIZE_SEALS != SIZE_SEALS {
            return Err(invalid("connection balance descriptor needs size seals"));
        }
        let size = file.metadata()?.len();
        let record_size = size_of::<Record>() as u64;
        if !size.is_multiple_of(record_size)
            || !(2..=MAX_SLOTS as u64).contains(&(size / record_size))
        {
            return Err(invalid("invalid connection balance mapping size"));
        }
        let slots = (size / record_size) as usize;
        if slot >= slots {
            return Err(invalid("connection balance slot out of range"));
        }
        Self::map(file.as_raw_fd(), slots)
    }

    fn map(fd: libc::c_int, slots: usize) -> io::Result<Self> {
        let size = slots * size_of::<Record>();
        // SAFETY: the file is sealed at this size. mmap returns page-aligned
        // storage, which meets the record alignment. Each AtomicU32's bit
        // pattern is valid, including the all-zero state of a new table.
        let pointer = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                size,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                fd,
                0,
            )
        };
        if pointer == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        let Some(start) = NonNull::new(pointer.cast::<Record>()) else {
            // SAFETY: mmap succeeded and returned this address and size.
            unsafe { libc::munmap(pointer, size) };
            return Err(io::Error::other(
                "connection balance mapped at address zero",
            ));
        };
        Ok(Self { start, slots })
    }

    fn records(&self) -> &[Record] {
        // SAFETY: the mapping's dimensions are fixed by seals and it stays
        // alive for the borrow. The records contain only atomic state.
        unsafe { std::slice::from_raw_parts(self.start.as_ptr(), self.slots) }
    }

    pub fn clear_slot(&self, slot: usize) -> io::Result<()> {
        let record = self
            .records()
            .get(slot)
            .ok_or_else(|| invalid("connection balance slot out of range"))?;
        record.0.store(0, Ordering::Relaxed);
        Ok(())
    }

    pub fn register(&self, slot: usize) -> io::Result<()> {
        self.records()[slot]
            .0
            .compare_exchange(0, ONLINE, Ordering::Relaxed, Ordering::Relaxed)
            .map_err(|_| invalid("connection balance slot is still in use"))?;
        Ok(())
    }

    pub fn deregister(&self, slot: usize) {
        self.records()[slot].0.fetch_and(COUNT, Ordering::Relaxed);
    }

    pub fn add_connection(&self, slot: usize) -> u32 {
        (self.records()[slot].0.fetch_add(1, Ordering::Relaxed) & COUNT) + 1
    }

    pub fn remove_connection(&self, slot: usize) {
        self.records()[slot].0.fetch_sub(1, Ordering::Relaxed);
    }

    pub fn peers(&self, slot: usize) -> impl Iterator<Item = u32> + '_ {
        self.records()
            .iter()
            .enumerate()
            .filter(move |&(index, _)| index != slot)
            .filter_map(|(_, record)| {
                let state = record.0.load(Ordering::Relaxed);
                (state & ONLINE != 0).then_some(state & COUNT)
            })
    }
}

impl Drop for Table {
    fn drop(&mut self) {
        // SAFETY: this Table owns this exact mapping; all borrows have ended.
        unsafe { libc::munmap(self.start.as_ptr().cast(), self.slots * size_of::<Record>()) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn inherited_mappings_share_counts_and_ignore_draining_workers() {
        let (file, supervisor) = Table::create(4).unwrap();
        let first = Table::inherited(file.as_raw_fd().into(), 0).unwrap();
        let second = Table::inherited(file.as_raw_fd().into(), 1).unwrap();
        first.register(0).unwrap();
        second.register(1).unwrap();
        assert_eq!(first.peers(0).collect::<Vec<_>>(), [0]);
        assert_eq!(first.add_connection(0), 1);
        assert_eq!(second.peers(1).collect::<Vec<_>>(), [1]);

        first.deregister(0);
        assert_eq!(second.peers(1).next(), None);
        assert!(first.register(0).is_err());
        first.remove_connection(0);
        first.register(0).unwrap();
        first.add_connection(0);
        drop(first); // Kernel drops this worker's mapping without changing its counts.
        supervisor.clear_slot(0).unwrap();
        assert_eq!(second.peers(1).next(), None);
        second.register(0).unwrap();
    }

    #[test]
    fn rejects_unsealed_or_invalid_inherited_descriptors() {
        let file = File::open("/dev/null").unwrap();
        assert!(Table::inherited(file.as_raw_fd().into(), 0).is_err());
        assert!(Table::inherited(-1, 0).is_err());
        assert!(Table::create(MAX_SLOTS + 1).is_err());
        let (file, table) = Table::create(4).unwrap();
        assert!(file.set_len(0).is_err());
        assert!(Table::inherited(file.as_raw_fd().into(), 4).is_err());
        assert!(table.clear_slot(4).is_err());
    }
}
