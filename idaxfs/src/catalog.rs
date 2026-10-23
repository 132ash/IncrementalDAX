//! Stable object identities; no content deduplication and no instance-local IDs.
use crate::durable::{range, read_json, sync_dir, write_json, Lock};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::os::unix::fs::{FileExt, MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};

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
}
fn raw_encoding() -> String {
    "raw".into()
}
#[derive(Default, Serialize, Deserialize)]
struct Registry {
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
        Ok(format!("owned-upper:{}", registry.next_source))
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
            registry.next = registry.next.checked_add(1).context("layer ID exhausted")?;
            LayerId(registry.next)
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
        let file = File::open(&record.path)?;
        if record.encoding == "raw" {
            ensure!(
                file.metadata()?.len() == record.length,
                "immutable layer length changed"
            );
        }
        let lease = Lock::shared(&self.root.join("leases").join(id.0.to_string()))?;
        Ok(Layer {
            record,
            file,
            _lease: lease,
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
}
impl Layer {
    pub fn record(&self) -> &LayerRecord {
        &self.record
    }
    pub fn read(&self, offset: u64, length: usize) -> Result<Vec<u8>> {
        ensure!(
            self.record.encoding == "raw",
            "encoded layer needs a LayerSource adapter"
        );
        range(self.record.length, offset, length as u64)?;
        let mut bytes = vec![0; length];
        self.file.read_exact_at(&mut bytes, offset)?;
        Ok(bytes)
    }
}
