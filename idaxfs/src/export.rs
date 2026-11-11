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
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub repeat: bool,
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
        Self::prepare_ranges(store, view, generation, false)
    }

    /// Explicit repeated-source ranges. Legacy exporters remain available for
    /// old controllers; new installations use compact_manifest() and CREATE_RANGES.
    pub fn prepare_compact(store: &SharedPageStore, view: &ViewIndex, generation: u64) -> Result<Self> {
        Self::prepare_ranges(store, view, generation, true)
    }

    fn prepare_ranges(store: &SharedPageStore, view: &ViewIndex, generation: u64, compact: bool) -> Result<Self> {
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
        let mut pinned_layers = std::collections::BTreeSet::new();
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
                if compact && last.logical + last.length == logical
                    && (last.repeat || last.length == PAGE_SIZE)
                    && last.page == region.page && last.file_offset == region.offset
                    && (last.device, last.inode) == (meta.dev(), meta.ino())
                {
                    last.repeat = true;
                    last.length += PAGE_SIZE;
                    continue;
                }
                if last.logical + last.length == logical
                    && !last.repeat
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
                repeat: false,
            });
            // One lease protects every exported offset of the same source.
            // Repeated ZERO aliases must not retain one flock per logical page.
            if pinned_layers.insert(region.page.layer) {
                handles.push(handle);
            }
        }
        Ok(Self {
            manifest: ExportManifest {
                version: if compact { 3 } else { 1 },
                generation,
                length: view.len(),
                catalog: store.preparer().catalog().root().into(),
                extents,
            },
            _handles: handles,
        })
    }

    /// One source identity/path per object, five integers per logical range.
    /// No content-derived identity and no expansion on the receiving side.
    pub fn compact_manifest(&self) -> serde_json::Value {
        let mut sources = Vec::new();
        let mut indices = std::collections::BTreeMap::new();
        let mut extents = Vec::new();
        for e in &self.manifest.extents {
            let key = (e.device, e.inode, e.page.layer);
            let index = *indices.entry(key).or_insert_with(|| {
                let index = sources.len();
                sources.push(serde_json::json!({"device":e.device, "inode":e.inode,
                    "layer":e.page.layer, "path":e.path}));
                index
            });
            extents.push((e.logical, e.length, index, e.file_offset, u64::from(e.repeat)));
        }
        serde_json::json!({"version":3, "generation":self.manifest.generation,
            "length":self.manifest.length, "catalog":self.manifest.catalog,
            "sources":sources, "extents":extents})
    }

    /// Save this prepared root before transferring the manifest to another
    /// process. It closes the GC gap before the receiver acquires file leases.
    pub fn prepared_view(&self) -> Result<ViewIndex> {
        let mut view = ViewIndex::chunked(self.manifest.length);
        for e in &self.manifest.extents {
            if e.repeat {
                // The existing durable radix format is shared once per image.
                // Bound its preparation scratch to one 64-page index chunk;
                // runtime transport and kernel installation retain the range.
                for start in (e.logical..e.logical + e.length).step_by((64 * PAGE_SIZE) as usize) {
                    let pages: Vec<_> = (start..(start + 64 * PAGE_SIZE).min(e.logical + e.length))
                        .step_by(PAGE_SIZE as usize)
                        .map(|logical| (logical, Address::Layer { id:e.page.layer, offset:e.page.offset }))
                        .collect();
                    view = view.apply_pages(&pages)?;
                }
                continue;
            }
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

#[cfg(test)]
mod lease_tests {
    use super::*;
    use crate::{catalog::LayerCatalog, repository::ViewRepository, sources::PagePreparer};
    use std::sync::Arc;

    #[test]
    fn repeated_source_is_one_range_and_restores_every_logical_alias() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let catalog = LayerCatalog::new(directory.path().join("store"))?;
        let repository = ViewRepository::new(catalog.clone())?;
        let store = SharedPageStore::new(Arc::new(PagePreparer::new(catalog)?));
        let export = ViewExport::prepare_compact(&store, &ViewIndex::empty(16 << 20), 1)?;
        assert_eq!(export.manifest.extents.len(), 1);
        assert!(export.manifest.extents[0].repeat);
        assert_eq!(export._handles.len(), 1);
        assert!(serde_json::to_vec(&export.compact_manifest())?.len() < 1024);
        let prepared = export.prepared_view()?;
        repository.save_view("compact", &prepared)?;
        drop(export);
        assert!(repository.collect()?.is_empty());
        for offset in [0, 4096, (16 << 20) - 4096] {
            let page = store.acquire_view(&prepared, offset)?;
            assert_eq!(fs::read(&page.region().path)?, vec![0; PAGE_SIZE as usize]);
            assert_eq!(page.region().offset, 0);
        }
        Ok(())
    }

    #[test]
    fn repeated_zero_extents_retain_one_lease_and_survive_gc() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let catalog = LayerCatalog::new(directory.path().join("store"))?;
        let repository = ViewRepository::new(catalog.clone())?;
        let store = SharedPageStore::new(Arc::new(PagePreparer::new(catalog)?));
        let view = ViewIndex::empty(16 << 20);
        let export = ViewExport::prepare(&store, &view, 1)?;
        assert_eq!(export.manifest.extents.len(), 4096);
        assert_eq!(export._handles.len(), 1);
        assert!(repository.collect()?.is_empty());
        let layer = export.manifest.extents[0].page.layer;
        for extent in &export.manifest.extents {
            assert_eq!(extent.page.layer, layer);
            assert_eq!(fs::read(&extent.path)?, vec![0; PAGE_SIZE as usize]);
        }
        drop(export);
        assert_eq!(repository.collect()?, vec![layer]);
        Ok(())
    }
}
