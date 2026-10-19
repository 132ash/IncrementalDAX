//! A single branch: immutable view + dense private pages. Mutable operations
//! require exclusive Rust access; Linux inode/page-table locking belongs outside.
use crate::{
    durable::{range, Lock},
    shared_pages::SharedPageStore,
    view::ViewIndex,
    writable::WritableLayer,
    PAGE_SIZE,
};
use anyhow::{ensure, Context, Result};
use std::{
    fs,
    path::{Path, PathBuf},
};

pub struct Instance {
    pub(crate) view: ViewIndex,
    pub(crate) store: SharedPageStore,
    pub(crate) upper: WritableLayer,
    pub(crate) directory: PathBuf,
    pub(crate) pending: bool,
    pub(crate) _owner: Lock,
    pub(crate) _view_lease: crate::repository::ViewHandle,
}
impl Instance {
    pub fn create(
        directory: impl AsRef<Path>,
        view: ViewIndex,
        store: SharedPageStore,
    ) -> Result<Self> {
        let lease = crate::repository::ViewRepository::new(store.preparer().catalog().clone())?
            .pin(&view)?;
        fs::create_dir(directory.as_ref())?;
        let owner = Lock::try_exclusive(&directory.as_ref().join("instance.lock"))?
            .context("instance already open")?;
        let upper = WritableLayer::create(directory.as_ref().join("upper-0.block"))?;
        Ok(Self {
            view,
            store,
            upper,
            directory: fs::canonicalize(directory)?,
            pending: false,
            _owner: owner,
            _view_lease: lease,
        })
    }
    pub fn view(&self) -> &ViewIndex {
        &self.view
    }
    pub fn writable(&self) -> &WritableLayer {
        &self.upper
    }
    pub fn directory(&self) -> &Path {
        &self.directory
    }
    pub fn read(&self, offset: u64, length: usize) -> Result<Vec<u8>> {
        ensure!(!self.pending, "checkpoint recovery required");
        range(self.view.len(), offset, length as u64)?;
        let mut bytes = Vec::with_capacity(length);
        let mut cursor = offset;
        while cursor < offset + length as u64 {
            let start = (cursor % PAGE_SIZE) as usize;
            let count = (PAGE_SIZE - start as u64).min(offset + length as u64 - cursor) as usize;
            let page = self.read_page(cursor / PAGE_SIZE)?;
            bytes.extend_from_slice(&page[start..start + count]);
            cursor += count as u64;
        }
        Ok(bytes)
    }
    fn read_page(&self, page: u64) -> Result<Vec<u8>> {
        if let Some(bytes) = self.upper.read_page(page)? {
            return Ok(bytes);
        }
        Ok(self
            .store
            .acquire_view(&self.view, page * PAGE_SIZE)?
            .map()?
            .bytes()
            .to_vec())
    }
    pub fn write(&mut self, offset: u64, data: &[u8]) -> Result<()> {
        ensure!(!self.pending, "checkpoint recovery required");
        range(self.view.len(), offset, data.len() as u64)?;
        let mut cursor = 0;
        while cursor < data.len() {
            let position = offset + cursor as u64;
            let page = position / PAGE_SIZE;
            let start = (position % PAGE_SIZE) as usize;
            let count = (PAGE_SIZE as usize - start).min(data.len() - cursor);
            let full = start == 0 && count == PAGE_SIZE as usize;
            let copied = !full && self.upper.private_offset(page).is_none();
            let mut bytes = if full {
                vec![0; PAGE_SIZE as usize]
            } else {
                self.read_page(page)?
            };
            bytes[start..start + count].copy_from_slice(&data[cursor..cursor + count]);
            self.upper.write_page(page, &bytes, copied)?;
            cursor += count;
        }
        Ok(())
    }
    pub fn zero(&mut self, offset: u64, length: u64) -> Result<()> {
        range(self.view.len(), offset, length)?;
        let zeros = [0; PAGE_SIZE as usize];
        let mut cursor = offset;
        while cursor < offset + length {
            let count = (offset + length - cursor).min(PAGE_SIZE) as usize;
            self.write(cursor, &zeros[..count])?;
            cursor += count as u64;
        }
        Ok(())
    }
    pub fn flush(&self) -> Result<()> {
        ensure!(!self.pending, "checkpoint recovery required");
        self.upper.flush()
    }
}
