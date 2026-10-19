//! Shared read-only mappings. A handle retains the underlying layer lease.
use crate::{
    catalog::Layer,
    sources::{FileRegion, PageId, PagePreparer},
    view::ViewIndex,
    PAGE_SIZE,
};
use anyhow::{ensure, Result};
use std::{fs::File, os::fd::AsRawFd, sync::Arc};

#[derive(Clone)]
pub struct SharedPageStore {
    preparer: Arc<PagePreparer>,
}
impl SharedPageStore {
    pub fn new(preparer: Arc<PagePreparer>) -> Self {
        Self { preparer }
    }
    pub fn preparer(&self) -> &Arc<PagePreparer> {
        &self.preparer
    }
    pub fn acquire(&self, page: PageId) -> Result<PageHandle> {
        let _transaction =
            crate::durable::Lock::shared(&self.preparer.catalog().root().join("lifecycle.lock"))?;
        let lease = self.preparer.catalog().open_layer(page.layer)?;
        let region = self.preparer.prepare_page(page)?;
        Ok(PageHandle {
            region,
            _lease: lease,
        })
    }
    pub fn acquire_view(&self, view: &ViewIndex, offset: u64) -> Result<PageHandle> {
        let _transaction =
            crate::durable::Lock::shared(&self.preparer.catalog().root().join("lifecycle.lock"))?;
        let region = self.preparer.prepare_view_page(view, offset)?;
        let lease = self.preparer.catalog().open_layer(region.page.layer)?;
        Ok(PageHandle {
            region,
            _lease: lease,
        })
    }
}
pub struct PageHandle {
    region: FileRegion,
    _lease: Layer,
}
impl PageHandle {
    pub fn region(&self) -> &FileRegion {
        &self.region
    }
    pub fn map(self) -> Result<PageMapping> {
        let file = File::open(&self.region.path)?;
        ensure!(
            self.region.offset <= i64::MAX as u64,
            "mmap offset overflow"
        );
        ensure!(
            file.metadata()?.len() >= self.region.offset + PAGE_SIZE,
            "mapping beyond EOF"
        );
        // SAFETY: page-aligned offset and full-length immutable file, retained
        // lease prevents unlink by our collector. External writers are forbidden.
        let pointer = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                PAGE_SIZE as usize,
                libc::PROT_READ,
                libc::MAP_SHARED,
                file.as_raw_fd(),
                self.region.offset as libc::off_t,
            )
        };
        if pointer == libc::MAP_FAILED {
            return Err(std::io::Error::last_os_error().into());
        }
        Ok(PageMapping {
            pointer,
            handle: self,
        })
    }
}
pub struct PageMapping {
    pointer: *mut libc::c_void,
    handle: PageHandle,
}
impl PageMapping {
    pub fn bytes(&self) -> &[u8] {
        // SAFETY: mapping is read-only, live until Drop, and exactly one page.
        unsafe { std::slice::from_raw_parts(self.pointer.cast(), PAGE_SIZE as usize) }
    }
    pub fn region(&self) -> &FileRegion {
        self.handle.region()
    }
}
impl Drop for PageMapping {
    fn drop(&mut self) {
        unsafe {
            libc::munmap(self.pointer, PAGE_SIZE as usize);
        }
    }
}
