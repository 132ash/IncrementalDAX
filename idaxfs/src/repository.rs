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
    collections::BTreeSet,
    fs,
    path::{Path, PathBuf},
};

pub struct ViewHandle {
    view: ViewIndex,
    _layers: Vec<Layer>,
}
impl ViewHandle {
    pub fn view(&self) -> &ViewIndex {
        &self.view
    }
}
#[derive(Clone)]
pub struct ViewRepository {
    catalog: LayerCatalog,
}
impl ViewRepository {
    pub fn new(catalog: LayerCatalog) -> Result<Self> {
        fs::create_dir_all(catalog.root().join("views"))?;
        Ok(Self { catalog })
    }
    pub(crate) fn transaction(&self) -> Result<Lock> {
        Lock::shared(&self.catalog.root().join("lifecycle.lock"))
    }
    pub fn pin(&self, view: &ViewIndex) -> Result<ViewHandle> {
        let _transaction = self.transaction()?;
        let layers = view
            .layer_ids()
            .into_iter()
            .map(|id| self.catalog.open_layer(id))
            .collect::<Result<Vec<_>>>()?;
        Ok(ViewHandle {
            view: view.clone(),
            _layers: layers,
        })
    }
    pub fn save_view(&self, name: &str, view: &ViewIndex) -> Result<()> {
        self.save_with_fault(name, view, false)
    }
    /// fail_before_publish is a deterministic storage test hook.
    pub fn save_with_fault(
        &self,
        name: &str,
        view: &ViewIndex,
        fail_before_publish: bool,
    ) -> Result<()> {
        let path = self.path(name)?;
        let _transaction = self.transaction()?;
        let _pin = self.pin(view)?;
        let _lock = Lock::exclusive(&self.catalog.root().join("views.lock"))?;
        if fail_before_publish {
            write_json(&path.with_extension("interrupted"), view)?;
            bail!("injected view save failure before publication");
        }
        write_json(&path, &view.persist(self.catalog.root())?)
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
    pub(crate) fn track_instance(&self, directory: &Path) -> Result<()> {
        let _lock = Lock::exclusive(&self.catalog.root().join("instances.lock"))?;
        let path = self.catalog.root().join("instances.json");
        let mut roots: BTreeSet<PathBuf> = if path.exists() {
            read_json(&path)?
        } else {
            BTreeSet::new()
        };
        roots.insert(directory.into());
        write_json(&path, &roots)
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
        for entry in fs::read_dir(self.catalog.root().join("views"))? {
            let path = entry?.path();
            if path.extension().is_some_and(|e| e == "json") {
                let view = self.read_view_path(&path)?;
                retained.extend(view.layer_ids());
            }
        }
        let path = self.catalog.root().join("instances.json");
        if path.exists() {
            let roots: BTreeSet<PathBuf> = read_json(&path)?;
            for root in roots {
                retained.extend(recovery_layers(&root, &self.catalog)?);
            }
        }
        self.catalog.collect_unreferenced(&retained)
    }
    fn read_view_path(&self, path: &Path) -> Result<ViewIndex> {
        let value: serde_json::Value = read_json(path)?;
        if value.get("format").is_some() {
            let stored: StoredView = serde_json::from_value(value)?;
            stored.load(self.catalog.root())
        } else {
            // Existing A1-A10 publications remain readable.
            Ok(serde_json::from_value(value)?)
        }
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
