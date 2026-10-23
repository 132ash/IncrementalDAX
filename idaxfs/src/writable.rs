//! Dense, page-aligned private block file. Logical-page placement is separate
//! from the immutable view index; sealing can reuse this same inode.
use crate::PAGE_SIZE;
use anyhow::{ensure, Result};
use std::{
    collections::BTreeMap,
    fs::{File, OpenOptions},
    os::unix::fs::FileExt,
    path::{Path, PathBuf},
};

pub struct WritableLayer {
    pub(crate) path: PathBuf,
    pub(crate) file: File,
    pub(crate) pages: BTreeMap<u64, u64>,
    copied_bytes: u64,
    error: Option<String>,
}
impl WritableLayer {
    pub(crate) fn open_empty(path: &Path) -> Result<Self> {
        let file = OpenOptions::new().read(true).write(true).open(path)?;
        ensure!(
            file.metadata()?.len() == 0,
            "uncheckpointed upper cannot be reopened without its index"
        );
        Ok(Self {
            path: path.into(),
            file,
            pages: BTreeMap::new(),
            copied_bytes: 0,
            error: None,
        })
    }
    pub fn create(path: impl AsRef<Path>) -> Result<Self> {
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .open(path.as_ref())?;
        Ok(Self {
            path: path.as_ref().into(),
            file,
            pages: BTreeMap::new(),
            copied_bytes: 0,
            error: None,
        })
    }
    pub fn path(&self) -> &Path {
        &self.path
    }
    pub fn page_count(&self) -> usize {
        self.pages.len()
    }
    pub fn copied_bytes(&self) -> u64 {
        self.copied_bytes
    }
    pub fn private_offset(&self, page: u64) -> Option<u64> {
        self.pages.get(&page).copied()
    }
    pub(crate) fn check_health(&self) -> Result<()> {
        ensure!(
            self.error.is_none(),
            "private backing write failed: {}",
            self.error.as_deref().unwrap_or_default()
        );
        Ok(())
    }
    pub fn read_page(&self, page: u64) -> Result<Option<Vec<u8>>> {
        self.check_health()?;
        if let Some(offset) = self.private_offset(page) {
            let mut bytes = vec![0; PAGE_SIZE as usize];
            self.file.read_exact_at(&mut bytes, offset)?;
            Ok(Some(bytes))
        } else {
            Ok(None)
        }
    }
    pub(crate) fn write_page(&mut self, page: u64, bytes: &[u8], copied: bool) -> Result<()> {
        self.check_health()?;
        ensure!(
            bytes.len() == PAGE_SIZE as usize,
            "private writes must contain a complete page"
        );
        let offset = self
            .private_offset(page)
            .unwrap_or(self.pages.len() as u64 * PAGE_SIZE);
        if let Err(error) = self.file.write_all_at(bytes, offset) {
            // An in-place write can modify part of the old page before failing.
            // Do not expose or seal those indeterminate bytes, even on retry.
            self.error = Some(error.to_string());
            return Err(error.into());
        }
        self.pages.insert(page, offset);
        if copied {
            self.copied_bytes += PAGE_SIZE;
        }
        Ok(())
    }
    pub fn flush(&self) -> Result<()> {
        self.check_health()?;
        Ok(self.file.sync_all()?)
    }
}
