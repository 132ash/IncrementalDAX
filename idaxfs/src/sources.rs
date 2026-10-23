//! Format adaptation. All higher layers consume complete 4 KiB pages.
use crate::{
    catalog::{Layer, LayerCatalog, LayerId},
    durable::{range, read_json, sync_dir, write_json, Lock},
    view::{Address, ViewIndex},
    PAGE_SIZE,
};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    fs::{self, File},
    io::Write,
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    sync::{Arc, Mutex},
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct PageId {
    pub layer: LayerId,
    pub offset: u64,
}
#[derive(Clone, Serialize, Deserialize)]
pub struct FileRegion {
    pub page: PageId,
    pub path: PathBuf,
    pub offset: u64,
    #[serde(skip)]
    pub(crate) lease: Option<Arc<Layer>>,
}

impl std::fmt::Debug for FileRegion {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("FileRegion")
            .field("page", &self.page)
            .field("path", &self.path)
            .field("offset", &self.offset)
            .finish()
    }
}

pub trait LayerSource: Send + Sync {
    fn read(&self, offset: u64, length: usize) -> Result<Vec<u8>>;
}

pub struct PagePreparer {
    catalog: LayerCatalog,
    adapters: Mutex<BTreeMap<LayerId, Arc<dyn LayerSource>>>,
}
impl PagePreparer {
    pub fn new(catalog: LayerCatalog) -> Result<Self> {
        fs::create_dir_all(catalog.root().join("pages"))?;
        Ok(Self {
            catalog,
            adapters: Mutex::new(BTreeMap::new()),
        })
    }
    pub fn catalog(&self) -> &LayerCatalog {
        &self.catalog
    }
    /// Attach an immutable byte reader (including AgentENV remote VirtualFile).
    /// It must implement the exact object registered under this ID.
    pub fn attach(&self, id: LayerId, source: Arc<dyn LayerSource>) -> Result<()> {
        self.catalog.open_layer(id)?;
        let mut adapters = self.adapters.lock().unwrap();
        ensure!(!adapters.contains_key(&id), "adapter already attached");
        adapters.insert(id, source);
        Ok(())
    }
    pub fn read(&self, id: LayerId, offset: u64, length: usize) -> Result<Vec<u8>> {
        let layer = self.catalog.open_layer(id)?;
        range(layer.record().length, offset, length as u64)?;
        let adapter = self.adapters.lock().unwrap().get(&id).cloned();
        #[cfg(feature = "overlaybd")]
        let adapter = if adapter.is_none() && layer.record().encoding == "zfile" {
            let opened: Arc<dyn LayerSource> =
                Arc::new(overlay::OverlaySource::open_zfile(&layer.record().path)?);
            Some(
                self.adapters
                    .lock()
                    .unwrap()
                    .entry(id)
                    .or_insert(opened)
                    .clone(),
            )
        } else {
            adapter
        };
        let data = if let Some(adapter) = adapter {
            adapter.read(offset, length)?
        } else {
            layer.read(offset, length)?
        };
        ensure!(
            data.len() == length,
            "source returned a short page; refusing publication"
        );
        Ok(data)
    }
    /// Stable key is layer identity and aligned offset, never the view ID.
    pub fn prepare_page(&self, page: PageId) -> Result<FileRegion> {
        let _transaction = Lock::shared(&self.catalog.root().join("lifecycle.lock"))?;
        ensure!(page.offset % PAGE_SIZE == 0, "unaligned page");
        let layer = self.catalog.open_layer(page.layer)?;
        drop(_transaction); // the object lease, not a global lock, spans slow I/O
        let layer = Arc::new(layer);
        let record = layer.record();
        ensure!(page.offset < record.length, "page outside layer");
        if record.encoding == "raw" && record.length - page.offset >= PAGE_SIZE {
            return Ok(FileRegion {
                page,
                path: record.path.clone(),
                offset: page.offset,
                lease: Some(layer.clone()),
            });
        }
        let base = self
            .catalog
            .root()
            .join("pages")
            .join(format!("{}-{}", page.layer.0, page.offset));
        let _lock = Lock::exclusive(&base.with_extension("lock"))?;
        let target = base.with_extension("data");
        if !target.exists() {
            let length = (record.length - page.offset).min(PAGE_SIZE) as usize;
            let mut data = self.read(page.layer, page.offset, length)?;
            data.resize(PAGE_SIZE as usize, 0);
            publish_page(&target, &data)?;
        }
        ensure!(
            fs::metadata(&target)?.len() == PAGE_SIZE,
            "invalid published page length"
        );
        Ok(FileRegion {
            page,
            path: target,
            offset: 0,
            lease: Some(layer),
        })
    }
    /// Normalize all contributors to page-relative coordinates. The key is
    /// identity/offset metadata, never a content digest or an instance ID.
    pub fn request_page(view: &ViewIndex, offset: u64) -> Result<(String, ViewIndex)> {
        ensure!(
            offset % PAGE_SIZE == 0 && offset < view.len(),
            "invalid view page"
        );
        let length = PAGE_SIZE.min(view.len() - offset);
        let spans = view.lookup(offset, length)?;
        let mut page = ViewIndex::empty(length);
        for span in spans {
            page = page.apply(span.offset - offset, span.length, span.address)?;
        }
        let key = serde_json::to_string(&(length, page.lookup(0, length)?))?;
        Ok((key, page))
    }

    /// A recipe contains every contributing identity AND source offset. Equal
    /// delta bytes over different parents therefore cannot alias a composite.
    pub fn prepare_view_page(&self, view: &ViewIndex, offset: u64) -> Result<FileRegion> {
        let (recipe, page) = Self::request_page(view, offset)?;
        let spans = page.lookup(0, page.len())?;
        if page.len() == PAGE_SIZE && spans.len() == 1 {
            if let Address::Layer { id, offset } = spans[0].address {
                if offset % PAGE_SIZE == 0 {
                    return self.prepare_page(PageId { layer: id, offset });
                }
            }
        }
        let transaction = Lock::shared(&self.catalog.root().join("lifecycle.lock"))?;
        let parents = page
            .layer_ids()
            .into_iter()
            .map(|id| self.catalog.open_layer(id))
            .collect::<Result<Vec<_>>>()?;
        drop(transaction);
        // Allocate a stable recipe work number briefly under the registry lock.
        // No network/decompression is performed with this global lock held.
        let work = {
            let _lock = Lock::exclusive(&self.catalog.root().join("recipes.lock"))?;
            let path = self.catalog.root().join("recipe-work.json");
            let mut table: BTreeMap<String, u64> = if path.exists() {
                read_json(&path)?
            } else {
                BTreeMap::new()
            };
            if let Some(id) = table.get(&recipe) {
                *id
            } else {
                let id = table.len() as u64 + 1;
                table.insert(recipe.clone(), id);
                write_json(&path, &table)?;
                id
            }
        };
        let base = self
            .catalog
            .root()
            .join("pages")
            .join(format!("recipe-{work}"));
        let _recipe_lock = Lock::exclusive(&base.with_extension("lock"))?;
        let source_ref = format!("composite:{recipe}");
        let existing = self
            .catalog
            .find_source(&source_ref)?
            .and_then(|id| self.catalog.open_layer(id).ok());
        let layer = if let Some(layer) = existing {
            layer
        } else {
            let mut data = vec![0; PAGE_SIZE as usize];
            for span in &spans {
                if let Address::Layer { id, offset } = span.address {
                    let bytes = self.read(id, offset, span.length as usize)?;
                    data[span.offset as usize..(span.offset + span.length) as usize]
                        .copy_from_slice(&bytes);
                }
            }
            let path = base.with_extension("data");
            publish_page(&path, &data)?;
            let _transaction = Lock::shared(&self.catalog.root().join("lifecycle.lock"))?;
            let id = self.catalog.register_layer(&source_ref, &path)?;
            let layer = self.catalog.open_layer(id)?;
            fs::remove_file(path)?;
            layer
        };
        drop(parents);
        Ok(FileRegion {
            page: PageId {
                layer: layer.record().id,
                offset: 0,
            },
            path: layer.record().path.clone(),
            offset: 0,
            lease: Some(Arc::new(layer)),
        })
    }
}
fn publish_page(path: &std::path::Path, data: &[u8]) -> Result<()> {
    let pending = path.with_extension("pending");
    // A previous interrupted preparation may leave a read-only pending inode.
    if pending.exists() {
        fs::remove_file(&pending)?;
    }
    let mut file = File::create(&pending)?;
    file.write_all(data)?;
    file.set_permissions(fs::Permissions::from_mode(0o444))?;
    file.sync_all()?;
    fs::rename(pending, path)?;
    sync_dir(path.parent().context("missing parent")?)
}

#[cfg(feature = "overlaybd")]
pub mod overlay {
    use super::*;
    use overlaybd::virtual_file::VirtualFile;
    /// Consume OverlayBD's already merged index. moffset belongs to the
    /// decompressed layer stream; it is never used to mmap a compressed file.
    pub fn import_mappings(
        length: u64,
        mappings: &[overlaybd::index::SegmentMapping],
        layers: &[LayerId],
    ) -> Result<ViewIndex> {
        let mut view = ViewIndex::empty(length);
        for m in mappings {
            let address = if m.zeroed {
                Address::Zero
            } else {
                Address::Layer {
                    id: *layers
                        .get(m.tag as usize)
                        .context("unknown OverlayBD layer tag")?,
                    offset: m
                        .moffset
                        .checked_mul(512)
                        .context("source offset overflow")?,
                }
            };
            view = view.apply(
                m.offset()
                    .checked_mul(512)
                    .context("logical offset overflow")?,
                m.length() as u64 * 512,
                address,
            )?;
        }
        Ok(view)
    }
    /// Blocking core adapter. Call from a normal thread / spawn_blocking, never
    /// from inside a Tokio async task. No parser or decompressor is reimplemented.
    pub struct OverlaySource {
        file: Arc<dyn VirtualFile>,
        runtime: tokio::runtime::Runtime,
    }
    impl OverlaySource {
        pub fn open_zfile(path: &std::path::Path) -> Result<Self> {
            let runtime = tokio::runtime::Builder::new_multi_thread()
                .worker_threads(1)
                .enable_all()
                .build()?;
            let source = Arc::new(overlaybd::backend::local::LocalFile::open_ro(path)?);
            let file = runtime.block_on(overlaybd::zfile::zfile_open_ro(source, false))?;
            Ok(Self {
                file: Arc::new(file),
                runtime,
            })
        }
        pub fn new(file: Arc<dyn VirtualFile>) -> Result<Self> {
            Ok(Self {
                file,
                runtime: tokio::runtime::Builder::new_multi_thread()
                    .worker_threads(1)
                    .enable_all()
                    .build()?,
            })
        }
    }
    impl LayerSource for OverlaySource {
        fn read(&self, offset: u64, length: usize) -> Result<Vec<u8>> {
            Ok(self
                .runtime
                .block_on(self.file.read_at(offset, length))?
                .to_vec())
        }
    }
}
