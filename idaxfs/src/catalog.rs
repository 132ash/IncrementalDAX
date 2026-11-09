//! Stable object identities; no content deduplication and no instance-local IDs.
use crate::durable::{range, read_json, sync_dir, write_json, Lock};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions};
use std::os::unix::fs::{FileExt, MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct LayerId(pub u64);

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct LayerRecord {
    pub id: LayerId,
    pub source_ref: String,
    pub length: u64,
    pub path: PathBuf,
    #[serde(default = "raw_encoding")]
    pub encoding: String,
    #[serde(default = "sealed_default")]
    pub sealed: bool,
    #[serde(default)]
    pub device: u64,
    #[serde(default)]
    pub inode: u64,
}
fn sealed_default() -> bool {
    true
}
fn raw_encoding() -> String {
    "raw".into()
}
#[derive(Clone, Default, Serialize, Deserialize)]
struct Registry {
    #[serde(default)]
    namespace: u32,
    next: u64,
    #[serde(default)]
    next_source: u64,
    objects: BTreeMap<String, LayerRecord>,
}

#[derive(Clone)]
pub struct LayerCatalog {
    root: PathBuf,
}
impl LayerCatalog {
    pub fn new(root: impl AsRef<Path>) -> Result<Self> {
        fs::create_dir_all(root.as_ref().join("layers"))?;
        fs::create_dir_all(root.as_ref().join("leases"))?;
        Ok(Self {
            root: fs::canonicalize(root)?,
        })
    }
    pub fn root(&self) -> &Path {
        &self.root
    }
    /// Retain immutable layer inodes in a new branch with its own layer IDs.
    /// Namespace allocation is shared by hard link, so descendants can branch
    /// after the original catalog directory has been released.
    pub fn branch(source: &Path, destination: &Path) -> Result<Self> {
        let source = Self::new(source)?;
        let _transaction = Lock::shared(&source.root.join("lifecycle.lock"))?;
        let _catalog = source.lock()?;
        let mut registry = source.registry()?;
        fs::create_dir(destination).context("branch destination must be new")?;
        let result = (|| {
            let branch = Self::new(destination)?;
            let _namespaces = Lock::exclusive(&source.root.join("namespaces.lock"))?;
            let allocator_path = source.root.join("namespaces.data");
            ensure!(
                registry.namespace == 0 || allocator_path.exists(),
                "missing branch namespace allocator"
            );
            let allocator = OpenOptions::new()
                .create(true)
                .truncate(false)
                .read(true)
                .write(true)
                .open(&allocator_path)?;
            let length = allocator.metadata()?.len();
            let complete = length / 8;
            ensure!(complete < u32::MAX as u64, "branch namespaces exhausted");
            if complete > 0 {
                let mut last = [0u8; 8];
                allocator.read_exact_at(&mut last, (complete - 1) * 8)?;
                ensure!(
                    u64::from_le_bytes(last) == complete,
                    "invalid namespace allocator"
                );
            }
            if length % 8 != 0 {
                allocator.set_len(complete * 8)?;
            }
            let namespace = complete + 1;
            allocator.write_all_at(&namespace.to_le_bytes(), complete * 8)?;
            allocator.sync_all()?;
            for name in ["namespaces.lock", "namespaces.data"] {
                fs::hard_link(source.root.join(name), branch.root.join(name))?;
            }
            sync_dir(&source.root)?;
            registry.namespace = namespace as u32;
            registry.next = 0;
            registry.next_source = 0;
            registry.objects.retain(|_, record| record.sealed);
            for record in registry.objects.values_mut() {
                let target = branch
                    .root
                    .join("layers")
                    .join(format!("{}.data", record.id.0));
                if record.path.exists() {
                    let meta = fs::metadata(&record.path)?;
                    Self::validate_record(record, &meta)?;
                    ensure!(meta.mode() & 0o222 == 0, "branch source must be immutable");
                    fs::hard_link(&record.path, &target)?;
                    let linked = fs::metadata(&target)?;
                    ensure!(
                        (meta.dev(), meta.ino()) == (linked.dev(), linked.ino()),
                        "branch source changed during import"
                    );
                    record.device = linked.dev();
                    record.inode = linked.ino();
                }
                record.path = target;
            }
            sync_dir(&branch.root.join("layers"))?;
            write_json(&branch.root.join("catalog.json"), &registry)?;
            sync_dir(&branch.root)?;
            sync_dir(branch.root.parent().context("branch parent")?)?;
            Ok(branch)
        })();
        if result.is_err() {
            fs::remove_dir_all(destination)?;
        }
        result
    }

    fn allocate_layer_id(registry: &mut Registry) -> Result<LayerId> {
        registry.next = registry.next.checked_add(1).context("layer ID exhausted")?;
        ensure!(
            registry.next <= u32::MAX as u64,
            "local layer IDs exhausted"
        );
        Ok(LayerId(
            (u64::from(registry.namespace) << 32) | registry.next,
        ))
    }

    fn validate_record(record: &LayerRecord, metadata: &fs::Metadata) -> Result<()> {
        ensure!(
            metadata.is_file() && metadata.mode() & 0o222 == 0,
            "published layer must be an immutable regular file"
        );
        ensure!(
            (record.device == 0 && record.inode == 0)
                || (record.device, record.inode) == (metadata.dev(), metadata.ino()),
            "immutable layer identity changed"
        );
        ensure!(
            record.encoding != "raw" || metadata.len() == record.length,
            "immutable layer length changed"
        );
        Ok(())
    }
    /// Reserve an unpublished source identity and retain its inode through GC.
    pub fn reserve_layer(&self, source_ref: &str, path: &Path) -> Result<Layer> {
        ensure!(!source_ref.is_empty(), "empty candidate identity");
        let _transaction = Lock::shared(&self.root.join("lifecycle.lock"))?;
        let _lock = self.lock()?;
        let mut registry = self.registry()?;
        let meta = fs::metadata(path)?;
        ensure!(meta.is_file(), "candidate must be a regular file");
        let record = if let Some(record) = registry.objects.get(source_ref) {
            ensure!(
                (record.device, record.inode) == (meta.dev(), meta.ino()),
                "candidate identity changed"
            );
            record.clone()
        } else {
            let id = Self::allocate_layer_id(&mut registry)?;
            let target = self.root.join("layers").join(format!("{}.data", id.0));
            if target.exists() {
                fs::remove_file(&target)?;
            }
            fs::hard_link(path, &target)?;
            sync_dir(&self.root.join("layers"))?;
            let record = LayerRecord {
                id,
                source_ref: source_ref.into(),
                path: target,
                length: meta.len(),
                encoding: raw_encoding(),
                sealed: false,
                device: meta.dev(),
                inode: meta.ino(),
            };
            registry.objects.insert(source_ref.into(), record.clone());
            write_json(&self.root.join("catalog.json"), &registry)?;
            record
        };
        let lease = Lock::shared(&self.root.join("leases").join(record.id.0.to_string()))?;
        Ok(Layer {
            file: File::open(&record.path)?,
            ready: Arc::new(AtomicBool::new(record.sealed)),
            record,
            _lease: lease,
        })
    }
    pub fn cancel_candidate(&self, id: LayerId) -> Result<()> {
        let _transaction = Lock::exclusive(&self.root.join("lifecycle.lock"))?;
        let _lock = self.lock()?;
        let mut registry = self.registry()?;
        let Some(record) = registry.objects.values().find(|r| r.id == id).cloned() else {
            return Ok(());
        };
        ensure!(!record.sealed, "published sources use normal GC");
        let _lease = Lock::try_exclusive(&self.root.join("leases").join(id.0.to_string()))?
            .context("candidate is leased")?;
        if record.path.exists() {
            fs::remove_file(&record.path)?;
            sync_dir(&self.root.join("layers"))?;
        }
        registry.objects.remove(&record.source_ref);
        write_json(&self.root.join("catalog.json"), &registry)
    }
    pub fn activate_layer(&self, layer: &Layer) -> Result<()> {
        let _lock = self.lock()?;
        let mut registry = self.registry()?;
        let record = registry
            .objects
            .get_mut(&layer.record.source_ref)
            .context("missing candidate")?;
        let meta = layer.file.metadata()?;
        let named = fs::metadata(&record.path)?;
        ensure!(
            record.id == layer.record.id
                && (meta.dev(), meta.ino()) == (record.device, record.inode)
                && (named.dev(), named.ino()) == (record.device, record.inode)
                && meta.mode() & 0o222 == 0,
            "candidate is not sealed"
        );
        layer.file.sync_all()?;
        record.length = meta.len();
        record.sealed = true;
        write_json(&self.root.join("catalog.json"), &registry)?;
        layer.ready.store(true, Ordering::Release);
        Ok(())
    }
    /// Reserve an identity for a newly owned upper, independent of reusable
    /// directory names or filesystem inode numbers. Persist before publishing
    /// a seal intent; a failed attempt may leave a harmless unused number.
    pub fn allocate_source_ref(&self) -> Result<String> {
        let _lock = self.lock()?;
        let mut registry = self.registry()?;
        registry.next_source = registry
            .next_source
            .checked_add(1)
            .context("source IDs exhausted")?;
        write_json(&self.root.join("catalog.json"), &registry)?;
        Ok(format!(
            "owned-upper:{}:{}",
            registry.namespace, registry.next_source
        ))
    }
    /// Transfer a new immutable upper and retain it across registration/GC.
    /// Callers that replay a persisted intent should use its reserved source
    /// reference instead; this operation always creates a new identity.
    pub fn register_owned_layer(&self, path: &Path) -> Result<Layer> {
        let _transaction = Lock::shared(&self.root.join("lifecycle.lock"))?;
        let source_ref = self.allocate_source_ref()?;
        let id = self.register_layer(&source_ref, path)?;
        self.open_layer(id)
    }
    /// The caller transfers immutable ownership: no writable fd/mapping or external
    /// writer may remain. Mode bits are a misuse check, not a security boundary.
    /// A hard link retains the original inode even if the input pathname moves.
    pub fn register_layer(&self, source_ref: &str, path: &Path) -> Result<LayerId> {
        if let Some(id) = self.find_source(source_ref)? {
            if self.open_layer(id).is_ok() {
                return Ok(id);
            }
        }
        self.register_encoded(source_ref, path, fs::metadata(path)?.len(), "raw")
    }
    /// The persisted encoding describes how to reopen the container; length is
    /// the uncompressed address space, not necessarily the container file size.
    pub fn register_encoded(
        &self,
        source_ref: &str,
        path: &Path,
        length: u64,
        encoding: &str,
    ) -> Result<LayerId> {
        ensure!(!source_ref.is_empty(), "empty source reference");
        let _lock = self.lock()?;
        let mut registry = self.registry()?;
        let previous = registry.objects.get(source_ref).cloned();
        if let Some(old) = &previous {
            if old.path.exists() {
                ensure!(old.sealed, "candidate requires explicit activation");
                Self::validate_record(old, &fs::metadata(&old.path)?)?;
                return Ok(old.id);
            }
        }
        let file = File::open(path)?;
        let meta = file.metadata()?;
        ensure!(meta.is_file(), "layer must be a regular file");
        ensure!(
            meta.permissions().mode() & 0o222 == 0,
            "published layer must be read-only"
        );
        file.sync_all()?;
        let id = if let Some(old) = previous {
            ensure!(
                old.length == length && old.encoding == encoding,
                "source reference changed after collection"
            );
            old.id
        } else {
            Self::allocate_layer_id(&mut registry)?
        };
        let target = self.root.join("layers").join(format!("{}.data", id.0));
        // An unpublished link from an interrupted transaction has no readers.
        if target.exists() {
            fs::remove_file(&target)?;
        }
        fs::hard_link(path, &target)
            .context("layer import needs same-filesystem immutable ownership")?;
        let linked = fs::metadata(&target)?;
        ensure!(
            (meta.dev(), meta.ino()) == (linked.dev(), linked.ino()),
            "source replaced during import"
        );
        sync_dir(&self.root.join("layers"))?;
        if encoding == "raw" {
            ensure!(length == meta.len(), "raw length mismatch");
        }
        registry.objects.insert(
            source_ref.into(),
            LayerRecord {
                id,
                source_ref: source_ref.into(),
                length,
                path: target,
                encoding: encoding.into(),
                sealed: true,
                device: meta.dev(),
                inode: meta.ino(),
            },
        );
        write_json(&self.root.join("catalog.json"), &registry)?;
        Ok(id)
    }
    pub fn open_layer(&self, id: LayerId) -> Result<Layer> {
        let _lock = self.lock()?;
        let record = self
            .registry()?
            .objects
            .into_values()
            .find(|r| r.id == id)
            .context("unknown layer ID")?;
        ensure!(record.sealed, "candidate layer is not published");
        let file = File::open(&record.path)?;
        Self::validate_record(&record, &file.metadata()?)?;
        let lease = Lock::shared(&self.root.join("leases").join(id.0.to_string()))?;
        Ok(Layer {
            record,
            file,
            _lease: lease,
            ready: Arc::new(AtomicBool::new(true)),
        })
    }
    pub fn find_source(&self, source_ref: &str) -> Result<Option<LayerId>> {
        let _lock = self.lock()?;
        Ok(self.registry()?.objects.get(source_ref).map(|r| r.id))
    }
    pub(crate) fn collect_unreferenced(
        &self,
        retained: &std::collections::BTreeSet<LayerId>,
    ) -> Result<Vec<LayerId>> {
        let _lock = self.lock()?;
        let registry = self.registry()?;
        let mut removed = Vec::new();
        for record in registry.objects.values() {
            // Candidate records are durable transaction ownership; cancellation
            // removes them explicitly after dropping prepared-root leases.
            if !record.sealed {
                continue;
            }
            if retained.contains(&record.id) || !record.path.exists() {
                continue;
            }
            let Some(_lease) =
                Lock::try_exclusive(&self.root.join("leases").join(record.id.0.to_string()))?
            else {
                continue;
            };
            fs::remove_file(&record.path)?;
            let prefix = format!("{}-", record.id.0);
            let pages = self.root.join("pages");
            if pages.exists() {
                for entry in fs::read_dir(&pages)? {
                    let path = entry?.path();
                    if path
                        .file_name()
                        .unwrap()
                        .to_string_lossy()
                        .starts_with(&prefix)
                        && path.extension().is_some_and(|e| e == "data")
                    {
                        fs::remove_file(path)?;
                    }
                }
                sync_dir(&pages)?;
            }
            removed.push(record.id);
        }
        sync_dir(&self.root.join("layers"))?;
        // Keep identity tombstones. Reimporting the same source restores its old
        // ID; a different object never receives a retired ID.
        Ok(removed)
    }
    fn registry(&self) -> Result<Registry> {
        let path = self.root.join("catalog.json");
        if path.exists() {
            read_json(&path)
        } else {
            Ok(Registry::default())
        }
    }
    fn lock(&self) -> Result<Lock> {
        Lock::exclusive(&self.root.join("catalog.lock"))
    }
}

pub struct Layer {
    record: LayerRecord,
    file: File,
    _lease: Lock,
    pub(crate) ready: Arc<AtomicBool>,
}
impl Layer {
    pub fn record(&self) -> &LayerRecord {
        &self.record
    }
    pub fn read(&self, offset: u64, length: usize) -> Result<Vec<u8>> {
        ensure!(
            self.record.sealed && self.record.encoding == "raw",
            "encoded layer needs a LayerSource adapter"
        );
        range(self.record.length, offset, length as u64)?;
        let mut bytes = vec![0; length];
        self.file.read_exact_at(&mut bytes, offset)?;
        Ok(bytes)
    }
}
