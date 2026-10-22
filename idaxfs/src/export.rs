//! Verified whole-page export. No GPA or VMM policy belongs in the view index.
use crate::{
    catalog::LayerId,
    shared_pages::{PageHandle, SharedPageStore},
    sources::PageId,
    view::{Address, ViewIndex},
    PAGE_SIZE,
};
use anyhow::{ensure, Result};
use serde::{Deserialize, Serialize};
use std::{fs, os::unix::fs::MetadataExt, path::PathBuf};

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ExportExtent {
    pub logical: u64,
    pub length: u64,
    pub page: PageId,
    pub path: PathBuf,
    pub file_offset: u64,
    pub device: u64,
    pub inode: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ExportManifest {
    pub version: u32,
    pub generation: u64,
    pub length: u64,
    pub catalog: PathBuf,
    pub extents: Vec<ExportExtent>,
}

/// Retains all exported objects, including prepared zero/composite pages which
/// are not necessarily present in the original view's layer IDs.
pub struct ViewExport {
    pub manifest: ExportManifest,
    _handles: Vec<PageHandle>,
}

impl ViewExport {
    pub fn prepare(store: &SharedPageStore, view: &ViewIndex, generation: u64) -> Result<Self> {
        let repository =
            crate::repository::ViewRepository::new(store.preparer().catalog().clone())?;
        let _sources = repository.pin(view)?;
        ensure!(generation != 0, "generation must be nonzero");
        ensure!(
            !view.is_empty() && view.len() % PAGE_SIZE == 0,
            "unaligned block view"
        );
        let mut extents: Vec<ExportExtent> = Vec::new();
        let mut handles = Vec::new();
        for logical in (0..view.len()).step_by(PAGE_SIZE as usize) {
            let handle = store.acquire_view(view, logical)?;
            let region = handle.region();
            let meta = fs::metadata(&region.path)?;
            ensure!(
                meta.is_file() && meta.mode() & 0o222 == 0,
                "export must be immutable"
            );
            ensure!(
                region.offset % PAGE_SIZE == 0
                    && region
                        .offset
                        .checked_add(PAGE_SIZE)
                        .is_some_and(|end| end <= meta.len()),
                "incomplete file page"
            );
            if let Some(last) = extents.last_mut() {
                if last.logical + last.length == logical
                    && last.page.layer == region.page.layer
                    && last.page.offset + last.length == region.page.offset
                    && last.file_offset + last.length == region.offset
                    && (last.device, last.inode) == (meta.dev(), meta.ino())
                {
                    last.length += PAGE_SIZE;
                    continue;
                }
            }
            extents.push(ExportExtent {
                logical,
                length: PAGE_SIZE,
                page: region.page,
                path: region.path.clone(),
                file_offset: region.offset,
                device: meta.dev(),
                inode: meta.ino(),
            });
            handles.push(handle);
        }
        Ok(Self {
            manifest: ExportManifest {
                version: 1,
                generation,
                length: view.len(),
                catalog: store.preparer().catalog().root().into(),
                extents,
            },
            _handles: handles,
        })
    }

    /// Save this prepared root before transferring the manifest to another
    /// process. It closes the GC gap before the receiver acquires file leases.
    pub fn prepared_view(&self) -> Result<ViewIndex> {
        let mut view = ViewIndex::empty(self.manifest.length);
        for e in &self.manifest.extents {
            view = view.apply(
                e.logical,
                e.length,
                Address::Layer {
                    id: e.page.layer,
                    offset: e.page.offset,
                },
            )?;
        }
        Ok(view)
    }

    pub fn layer_ids(&self) -> std::collections::BTreeSet<LayerId> {
        self.manifest.extents.iter().map(|e| e.page.layer).collect()
    }
}
