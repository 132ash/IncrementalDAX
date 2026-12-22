//! Count requested lower-file writes, including attempts returning an error.
//! An mmap store or host writeback is deliberately outside this counter.
use super::LocalFile;
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};

#[derive(Default)]
pub struct LateCount {
    bytes: AtomicU64,
    page: AtomicU64,
    overlap: AtomicU64,
}

impl LateCount {
    pub(crate) fn watch(&self, offset: u64) {
        self.page.store(offset, Relaxed);
    }

    pub fn bytes(&self) -> u64 {
        self.bytes.load(Relaxed)
    }

    pub fn overlap(&self) -> u64 {
        self.overlap.load(Relaxed)
    }
}

impl LocalFile {
    pub(super) fn observe(&self, offset: u64, len: usize) {
        let counter = &self.late_count;
        counter.bytes.fetch_add(len as u64, Relaxed);
        let p = counter.page.load(Relaxed);
        if p != 0 {
            let end = offset.saturating_add(len as u64).min(p + 4096);
            counter
                .overlap
                .fetch_add(end.saturating_sub(offset.max(p)), Relaxed);
        }
    }
}
