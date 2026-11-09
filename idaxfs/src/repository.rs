//! Saved roots and process-owned leases. GC owns an exclusive lifecycle lock;
//! open/save/prepare/seal hold it shared until their layer leases are established.
use crate::{
    catalog::{Layer, LayerCatalog, LayerId},
    checkpoint::recovery_layers,
    durable::{read_json, sync_dir, write_json, Lock},
    index_store::StoredView,
    view::ViewIndex,
};
use anyhow::{bail, ensure, Context, Result};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, Weak,
    },
    time::Instant,
};

pub(crate) struct NodeLease {
    _layers: Vec<Arc<Layer>>,
    pending: Vec<Arc<AtomicBool>>,
}
pub struct PreparedView {
    _view: ViewIndex,
    _lease: Option<Arc<NodeLease>>,
    root: Vec<u8>,
}
impl PreparedView {
    pub fn root_record(&self) -> &[u8] {
        &self.root
    }
}
#[derive(Default, serde::Serialize)]
pub struct PinStats {
    pub visited_nodes: u64,
    pub reused_subtrees: u64,
    pub opened_layers: u64,
    pub reused_layers: u64,
}
#[derive(Default, serde::Serialize)]
pub struct SaveStats {
    pub pin_ms: f64,
    pub index_ms: f64,
    pub publish_ms: f64,
    pub pin: PinStats,
    pub index: crate::index_store::IndexStats,
}
pub struct ViewHandle {
    view: ViewIndex,
    _lease: Option<Arc<NodeLease>>,
}
impl ViewHandle {
    pub fn view(&self) -> &ViewIndex {
        &self.view
    }
}
#[derive(Clone)]
pub struct ViewRepository {
    catalog: LayerCatalog,
    layers: Arc<Mutex<BTreeMap<LayerId, Weak<Layer>>>>,
}
impl ViewRepository {
    pub fn new(catalog: LayerCatalog) -> Result<Self> {
        fs::create_dir_all(catalog.root().join("views"))?;
        Ok(Self {
            catalog,
            layers: Default::default(),
        })
    }
    pub(crate) fn transaction(&self) -> Result<Lock> {
        Lock::shared(&self.catalog.root().join("lifecycle.lock"))
    }
    pub fn pin(&self, view: &ViewIndex) -> Result<ViewHandle> {
        self.pin_counted(view).map(|(handle, _)| handle)
    }
    /// Persist reusable base nodes without replacing its named publication.
    pub fn cache_view(&self, view: &ViewIndex) -> Result<(ViewHandle, SaveStats)> {
        let _transaction = self.transaction()?;
        let start = Instant::now();
        let (handle, pin) = self.pin_counted(view)?;
        let pin_ms = start.elapsed().as_secs_f64() * 1000.0;
        let start = Instant::now();
        let (_, index) = view.persist_profiled(self.catalog.root())?;
        Ok((
            handle,
            SaveStats {
                pin_ms,
                pin,
                index,
                index_ms: start.elapsed().as_secs_f64() * 1000.0,
                publish_ms: 0.0,
            },
        ))
    }
    pub fn prepare_view(
        &self,
        view: &ViewIndex,
        source: &Arc<Layer>,
    ) -> Result<(PreparedView, SaveStats)> {
        let _transaction = self.transaction()?;
        self.layers
            .lock()
            .unwrap()
            .insert(source.record().id, Arc::downgrade(source));
        let mut stats = SaveStats::default();
        let start = Instant::now();
        let lease = self.pin_summary(view, &mut stats.pin)?;
        stats.pin_ms = start.elapsed().as_secs_f64() * 1000.0;
        let start = Instant::now();
        let (stored, index) = view.persist_profiled(self.catalog.root())?;
        stats.index = index;
        stats.index_ms = start.elapsed().as_secs_f64() * 1000.0;
        Ok((
            PreparedView {
                _view: view.clone(),
                _lease: lease,
                root: serde_json::to_vec(&stored)?,
            },
            stats,
        ))
    }
    pub fn load_prepared(&self, bytes: &[u8]) -> Result<ViewIndex> {
        serde_json::from_slice::<StoredView>(bytes)?.load(self.catalog.root())
    }
    pub fn pin_counted(&self, view: &ViewIndex) -> Result<(ViewHandle, PinStats)> {
        let _transaction = self.transaction()?;
        self.layers
            .lock()
            .unwrap()
            .retain(|_, layer| layer.strong_count() > 0);
        let mut stats = PinStats::default();
        let lease = self.pin_summary(view, &mut stats)?;
        ensure!(
            lease
                .as_ref()
                .is_none_or(|l| l.pending.iter().all(|r| r.load(Ordering::Acquire))),
            "view references an unpublished candidate"
        );
        Ok((
            ViewHandle {
                view: view.clone(),
                _lease: lease,
            },
            stats,
        ))
    }
    fn pin_summary(
        &self,
        view: &ViewIndex,
        stats: &mut PinStats,
    ) -> Result<Option<Arc<NodeLease>>> {
        if view.layer_bytes.is_empty() {
            return Ok(None);
        }
        stats.visited_nodes = 1;
        let mut leases = view.leases.lock().unwrap();
        if let Some(lease) = leases.get(self.catalog.root()).and_then(Weak::upgrade) {
            stats.reused_subtrees += 1;
            return Ok(Some(lease));
        }
        let mut layers = Vec::new();
        for id in view.layer_ids() {
            let mut cache = self.layers.lock().unwrap();
            let layer = match cache.get(&id).and_then(Weak::upgrade) {
                Some(layer) => {
                    stats.reused_layers += 1;
                    layer
                }
                None => {
                    let layer = Arc::new(self.catalog.open_layer(id)?);
                    cache.insert(id, Arc::downgrade(&layer));
                    stats.opened_layers += 1;
                    layer
                }
            };
            layers.push(layer);
        }
        let pending = layers
            .iter()
            .filter(|layer| !layer.ready.load(Ordering::Acquire))
            .map(|layer| layer.ready.clone())
            .collect();
        let lease = Arc::new(NodeLease {
            _layers: layers,
            pending,
        });
        leases.insert(self.catalog.root().into(), Arc::downgrade(&lease));
        Ok(Some(lease))
    }
    pub fn save_view(&self, name: &str, view: &ViewIndex) -> Result<()> {
        self.save_view_retained(name, view).map(|_| ())
    }
    /// Publish and keep the exact tree leased, returning the serialized root
    /// revision from inside the publication lock. Resident callers may cache
    /// it without confusing a concurrent same-name replacement with this tree.
    pub fn save_view_retained(
        &self,
        name: &str,
        view: &ViewIndex,
    ) -> Result<(ViewHandle, Vec<u8>)> {
        self.save_view_profiled(name, view)
            .map(|(handle, bytes, _)| (handle, bytes))
    }
    pub fn save_view_profiled(
        &self,
        name: &str,
        view: &ViewIndex,
    ) -> Result<(ViewHandle, Vec<u8>, SaveStats)> {
        let path = self.path(name)?;
        let _transaction = self.transaction()?;
        let start = Instant::now();
        let (pin, pin_stats) = self.pin_counted(view)?;
        let mut stats = SaveStats {
            pin_ms: start.elapsed().as_secs_f64() * 1000.0,
            pin: pin_stats,
            ..SaveStats::default()
        };
        let start = Instant::now();
        let _lock = Lock::exclusive(&self.catalog.root().join("views.lock"))?;
        let (stored, index) = view.persist_profiled(self.catalog.root())?;
        stats.index = index;
        stats.index_ms = start.elapsed().as_secs_f64() * 1000.0;
        let start = Instant::now();
        let publication = serde_json::to_vec(&stored)?;
        write_json(&path, &stored)?;
        stats.publish_ms = start.elapsed().as_secs_f64() * 1000.0;
        Ok((pin, publication, stats))
    }
    /// fail_before_publish is a deterministic storage test hook.
    pub fn save_with_fault(
        &self,
        name: &str,
        view: &ViewIndex,
        fail_before_publish: bool,
    ) -> Result<()> {
        if !fail_before_publish {
            return self.save_view(name, view);
        }
        let path = self.path(name)?;
        let _transaction = self.transaction()?;
        let _pin = self.pin(view)?;
        let _lock = Lock::exclusive(&self.catalog.root().join("views.lock"))?;
        let stored = view.persist(self.catalog.root())?;
        write_json(&path.with_extension("interrupted"), &stored)?;
        bail!("injected view save failure before publication");
    }
    pub fn load_view(&self, name: &str) -> Result<ViewHandle> {
        let _transaction = self.transaction()?;
        let view = self.read_view_path(&self.path(name)?)?;
        self.pin(&view)
    }
    pub fn delete_view(&self, name: &str) -> Result<()> {
        let _transaction = self.transaction()?;
        let _lock = Lock::exclusive(&self.catalog.root().join("views.lock"))?;
        fs::remove_file(self.path(name)?)?;
        sync_dir(&self.catalog.root().join("views"))
    }
    pub(crate) fn track_prepared(&self, record: &Path, retained: bool) -> Result<()> {
        let _transaction = self.transaction()?;
        let _lock = Lock::exclusive(&self.catalog.root().join("prepared-roots.lock"))?;
        let path = self.catalog.root().join("prepared-roots.json");
        let mut roots: BTreeSet<PathBuf> = if path.exists() {
            read_json(&path)?
        } else {
            BTreeSet::new()
        };
        let record = fs::canonicalize(record.parent().context("prepared record needs a parent")?)?
            .join(record.file_name().context("prepared record needs a name")?);
        let changed = if retained {
            roots.insert(record)
        } else {
            roots.remove(&record)
        };
        if changed {
            write_json(&path, &roots)
        } else {
            Ok(())
        }
    }
    pub(crate) fn track_instance(&self, directory: &Path) -> Result<()> {
        let _lock = Lock::exclusive(&self.catalog.root().join("instances.lock"))?;
        let path = self.catalog.root().join("instances.json");
        let mut roots: BTreeSet<PathBuf> = if path.exists() {
            read_json(&path)?
        } else {
            BTreeSet::new()
        };
        if roots.insert(directory.into()) {
            write_json(&path, &roots)
        } else {
            Ok(())
        }
    }
    /// Explicitly relinquish on-disk checkpoint recovery for a closed instance.
    /// Files owned by callers are never recursively deleted by this API.
    pub fn forget_instance(&self, directory: &Path) -> Result<()> {
        let _transaction = self.transaction()?;
        let directory = fs::canonicalize(directory)?;
        let _owner = Lock::try_exclusive(&directory.join("instance.lock"))?
            .context("instance is running")?;
        ensure!(
            !directory.join("seal.json").exists(),
            "recover interrupted checkpoint before forgetting it"
        );
        let _lock = Lock::exclusive(&self.catalog.root().join("instances.lock"))?;
        let path = self.catalog.root().join("instances.json");
        let mut roots: BTreeSet<PathBuf> = if path.exists() {
            read_json(&path)?
        } else {
            BTreeSet::new()
        };
        roots.remove(&directory);
        write_json(&path, &roots)
    }
    pub fn collect(&self) -> Result<Vec<LayerId>> {
        let _transaction = Lock::exclusive(&self.catalog.root().join("lifecycle.lock"))?;
        let mut retained = BTreeSet::new();
        let mut stores = BTreeSet::new();
        for entry in fs::read_dir(self.catalog.root().join("views"))? {
            let path = entry?.path();
            if path.extension().is_some_and(|e| e == "json") {
                let view = self.read_view_path(&path)?;
                retained.extend(view.layer_ids());
                stores.extend(view.stores.keys().copied());
            }
        }
        let prepared = self.catalog.root().join("prepared-roots.json");
        if prepared.exists() {
            let roots: BTreeSet<PathBuf> = read_json(&prepared)?;
            for record in roots {
                if record.try_exists()? {
                    let record: serde_json::Value = read_json(&record)?;
                    let stored: StoredView = serde_json::from_value(record["root"].clone())?;
                    let view = stored.load(self.catalog.root())?;
                    retained.extend(view.layer_ids());
                    stores.extend(view.stores.keys().copied());
                }
            }
        }
        let path = self.catalog.root().join("instances.json");
        if path.exists() {
            let roots: BTreeSet<PathBuf> = read_json(&path)?;
            for root in roots {
                retained.extend(recovery_layers(&root, &self.catalog)?);
                stores.extend(crate::checkpoint::recovery_stores(&root, &self.catalog)?);
            }
        }
        crate::index_store::collect_stores(self.catalog.root(), &stores)?;
        self.catalog.collect_unreferenced(&retained)
    }
    fn read_view_path(&self, path: &Path) -> Result<ViewIndex> {
        let stored: StoredView = read_json(path)?;
        stored.load(self.catalog.root())
    }
    fn path(&self, name: &str) -> Result<PathBuf> {
        ensure!(
            !name.is_empty()
                && name
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_'),
            "invalid view name"
        );
        Ok(self
            .catalog
            .root()
            .join("views")
            .join(format!("{name}.json")))
    }
}
