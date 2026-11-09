//! Immutable radix records addressed by stable store identity and byte offset.
use crate::{
    catalog::LayerId,
    durable::{read_json, sync_dir, write_json, Lock},
    view::{Address, Extent, Node, NodeData, ViewIndex},
};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File, OpenOptions},
    io::{BufWriter, Read, Write},
    os::{
        fd::AsRawFd,
        unix::fs::{MetadataExt, PermissionsExt},
    },
    path::{Path, PathBuf},
    sync::Arc,
    time::Instant,
};

#[derive(Default, Serialize)]
pub struct IndexStats {
    pub appended_nodes: usize,
    pub appended_bytes: u64,
    pub reused_nodes: usize,
    pub append_ms: f64,
    pub sync_ms: f64,
    pub directory_ms: f64,
}
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct NodeRef {
    pub store_id: u64,
    pub offset: u64,
}
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct StoreRecord {
    pub id: u64,
    pub device: u64,
    pub inode: u64,
}
#[derive(Clone)]
pub(crate) struct SavedNode {
    pub reference: NodeRef,
    pub stores: Arc<BTreeMap<u64, StoreRecord>>,
    pub layers: Arc<BTreeSet<LayerId>>,
}
#[derive(Serialize, Deserialize)]
#[serde(untagged)]
pub(crate) enum StoredView {
    Reference(StoredRoot),
    Local(LocalRoot),
    Legacy(ViewIndex),
}
#[derive(Serialize, Deserialize)]
pub(crate) struct StoredRoot {
    format: u32,
    length: u64,
    root: Option<NodeRef>,
    chunk_bits: u32,
    layers: Vec<(LayerId, u64)>,
    stores: Vec<StoreRecord>,
}
#[derive(Serialize, Deserialize)]
pub(crate) struct LocalRoot {
    format: u32,
    length: u64,
    root: Option<u64>,
    #[serde(default)]
    chunk_bits: u32,
}
#[derive(Serialize, Deserialize)]
struct StoredNode {
    left: Option<NodeRef>,
    right: Option<NodeRef>,
    spans: Vec<Extent>,
    stores: Vec<u64>,
    layers: BTreeSet<LayerId>,
}
#[derive(Serialize, Deserialize)]
struct LocalNode {
    left: Option<u64>,
    right: Option<u64>,
    spans: Vec<Extent>,
}

fn new_store(directory: &Path) -> Result<StoreRecord> {
    let path = directory.join("nodes.data");
    let file = OpenOptions::new().create(true).append(true).open(&path)?;
    let metadata = file.metadata()?;
    let mut random = File::open("/dev/urandom")?;
    let id = loop {
        let mut bytes = [0; 8];
        random.read_exact(&mut bytes)?;
        let id = u64::from_le_bytes(bytes);
        if id != 0 && !directory.join("stores").join(format!("{id}.data")).exists() {
            break id;
        }
    };
    file.sync_all()?;
    let record = StoreRecord {
        id,
        device: metadata.dev(),
        inode: metadata.ino(),
    };
    write_json(&directory.join("store.json"), &record)?;
    Ok(record)
}
fn finish_rotation(directory: &Path) -> Result<StoreRecord> {
    let intent = directory.join("index-rotation.json");
    let old: StoreRecord = read_json(&intent)?;
    if !directory.join("legacy-store.json").exists() {
        write_json(&directory.join("legacy-store.json"), &old)?;
    }
    let current = directory.join("nodes.data");
    let sealed = directory.join("stores").join(format!("{}.data", old.id));
    fs::create_dir_all(directory.join("stores"))?;
    if !sealed.exists() {
        validate(&current, &old)?;
        fs::hard_link(&current, &sealed)?;
    }
    validate(&sealed, &old)?;
    fs::set_permissions(&sealed, fs::Permissions::from_mode(0o444))?;
    File::open(&sealed)?.sync_all()?;
    sync_dir(&directory.join("stores"))?;
    if current.exists() && validate(&current, &old).is_ok() {
        fs::remove_file(&current)?;
    }
    if current.exists() {
        ensure!(
            fs::metadata(&current)?.len() == 0,
            "interrupted rotation has writable data"
        );
    }
    let previous: StoreRecord = read_json(&directory.join("store.json"))?;
    let next = if previous.id != old.id && validate(&current, &previous).is_ok() {
        previous
    } else {
        new_store(directory)?
    };
    fs::remove_file(intent)?;
    sync_dir(directory)?;
    Ok(next)
}
fn own_store(directory: &Path) -> Result<StoreRecord> {
    if directory.join("index-rotation.json").exists() {
        return finish_rotation(directory);
    }
    let path = directory.join("store.json");
    if path.exists() {
        let record: StoreRecord = read_json(&path)?;
        validate(&directory.join("nodes.data"), &record)?;
        Ok(record)
    } else {
        new_store(directory)
    }
}
fn validate(path: &Path, record: &StoreRecord) -> Result<()> {
    let metadata = fs::metadata(path)?;
    ensure!(
        metadata.is_file() && (metadata.dev(), metadata.ino()) == (record.device, record.inode),
        "index store identity changed"
    );
    Ok(())
}
fn store_path(directory: &Path, record: &StoreRecord) -> Result<PathBuf> {
    let foreign = directory.join("stores").join(format!("{}.data", record.id));
    if foreign.exists() {
        validate(&foreign, record)?;
        return Ok(foreign);
    }
    let own: StoreRecord = read_json(&directory.join("store.json"))?;
    ensure!(own == *record, "missing index store {}", record.id);
    let path = directory.join("nodes.data");
    validate(&path, record)?;
    Ok(path)
}

impl ViewIndex {
    pub(crate) fn persist(&self, directory: &Path) -> Result<StoredView> {
        self.persist_profiled(directory).map(|(view, _)| view)
    }
    pub(crate) fn persist_profiled(&self, directory: &Path) -> Result<(StoredView, IndexStats)> {
        let _lock = Lock::exclusive(&directory.join("nodes.lock"))?;
        let own = own_store(directory)?;
        let file = OpenOptions::new()
            .append(true)
            .open(directory.join("nodes.data"))?;
        let before = file.metadata()?.len();
        let mut writer = BufWriter::with_capacity(64 * 1024, file);
        let mut saved = Vec::new();
        let mut stores = BTreeMap::new();
        let mut layers = BTreeSet::new();
        let mut offset = before;
        let mut stats = IndexStats::default();
        let start = Instant::now();
        let root = save_node(
            &self.root,
            directory,
            &own,
            &mut writer,
            &mut offset,
            &mut saved,
            &mut stores,
            &mut layers,
            &mut stats,
        )?;
        writer.flush()?;
        stats.appended_nodes = saved.len();
        stats.appended_bytes = offset - before;
        stats.append_ms = start.elapsed().as_secs_f64() * 1000.0;
        let start = Instant::now();
        writer.get_ref().sync_all()?;
        stats.sync_ms = start.elapsed().as_secs_f64() * 1000.0;
        let start = Instant::now();
        sync_dir(directory)?;
        stats.directory_ms = start.elapsed().as_secs_f64() * 1000.0;
        ensure!(
            layers == self.layer_ids(),
            "root layer summary differs from tree"
        );
        for (node, saved) in saved {
            node.saved
                .lock()
                .unwrap()
                .insert(saved.reference.store_id, saved);
        }
        Ok((
            StoredView::Reference(StoredRoot {
                format: 4,
                chunk_bits: self.chunk_bits,
                length: self.length,
                root,
                layers: self
                    .layer_bytes
                    .iter()
                    .map(|(&id, &bytes)| (id, bytes))
                    .collect(),
                stores: stores.values().cloned().collect(),
            }),
            stats,
        ))
    }
}
#[allow(clippy::too_many_arguments)]
fn save_node(
    node: &Option<Arc<Node>>,
    directory: &Path,
    own: &StoreRecord,
    file: &mut BufWriter<File>,
    offset: &mut u64,
    pending: &mut Vec<(Arc<Node>, SavedNode)>,
    stores: &mut BTreeMap<u64, StoreRecord>,
    layers: &mut BTreeSet<LayerId>,
    stats: &mut IndexStats,
) -> Result<Option<NodeRef>> {
    let Some(node) = node else { return Ok(None) };
    let cached: Vec<_> = node.saved.lock().unwrap().values().cloned().collect();
    for cached in cached
        .into_iter()
        .map(Ok::<_, anyhow::Error>)
        .chain(node.source.iter().map(LazyNode::saved))
    {
        let cached = cached?;
        if cached
            .stores
            .values()
            .all(|record| store_path(directory, record).is_ok())
        {
            stores.extend(
                cached
                    .stores
                    .iter()
                    .map(|(&id, record)| (id, record.clone())),
            );
            layers.extend(cached.layers.iter().copied());
            stats.reused_nodes += 1;
            return Ok(Some(cached.reference));
        }
    }
    let data = node.data()?;
    let mut subtree_stores = BTreeMap::new();
    let mut subtree_layers = BTreeSet::new();
    let left = save_node(
        &data.left,
        directory,
        own,
        file,
        offset,
        pending,
        &mut subtree_stores,
        &mut subtree_layers,
        stats,
    )?;
    let right = save_node(
        &data.right,
        directory,
        own,
        file,
        offset,
        pending,
        &mut subtree_stores,
        &mut subtree_layers,
        stats,
    )?;
    subtree_stores.insert(own.id, own.clone());
    for span in &data.spans {
        if let Address::Layer { id, .. } = span.address {
            subtree_layers.insert(id);
        }
    }
    let record = StoredNode {
        left,
        right,
        spans: data.spans.clone(),
        stores: subtree_stores.keys().copied().collect(),
        layers: subtree_layers.clone(),
    };
    let bytes = serde_json::to_vec(&record)?;
    ensure!(bytes.len() <= 1 << 20, "oversized index node");
    let reference = NodeRef {
        store_id: own.id,
        offset: offset.checked_add(1).context("index capacity")?,
    };
    file.write_all(&u32::try_from(bytes.len())?.to_le_bytes())?;
    file.write_all(&bytes)?;
    *offset = offset
        .checked_add(4 + bytes.len() as u64)
        .context("index capacity")?;
    stores.extend(
        subtree_stores
            .iter()
            .map(|(&id, record)| (id, record.clone())),
    );
    layers.extend(subtree_layers.iter().copied());
    pending.push((
        node.clone(),
        SavedNode {
            reference,
            stores: Arc::new(subtree_stores),
            layers: Arc::new(subtree_layers),
        },
    ));
    Ok(Some(reference))
}

struct StoreSet {
    mappings: BTreeMap<u64, NodeMapping>,
    records: Arc<BTreeMap<u64, StoreRecord>>,
    layers: BTreeSet<LayerId>,
}
pub(crate) struct LazyNode {
    reference: NodeRef,
    stores: Arc<StoreSet>,
    depth: u32,
}
impl LazyNode {
    fn record(&self) -> Result<StoredNode> {
        let bytes = self
            .stores
            .mappings
            .get(&self.reference.store_id)
            .context("unknown node store")?
            .bytes();
        let record: StoredNode =
            serde_json::from_slice(record_bytes(bytes, self.reference.offset)?)?;
        ensure!(
            record.stores.contains(&self.reference.store_id),
            "missing own store dependency"
        );
        ensure!(
            record.layers.is_subset(&self.stores.layers),
            "node layer differs from root summary"
        );
        Ok(record)
    }
    fn saved(&self) -> Result<SavedNode> {
        let record = self.record()?;
        let mut stores = BTreeMap::new();
        for id in record.stores {
            stores.insert(
                id,
                self.stores
                    .records
                    .get(&id)
                    .context("missing store dependency")?
                    .clone(),
            );
        }
        Ok(SavedNode {
            reference: self.reference,
            stores: Arc::new(stores),
            layers: Arc::new(record.layers),
        })
    }
    pub(crate) fn read(&self) -> Result<NodeData> {
        let record = self.record()?;
        for span in &record.spans {
            if let Address::Layer { id, .. } = span.address {
                ensure!(
                    record.layers.contains(&id),
                    "leaf layer differs from summary"
                );
            }
        }
        validate_shape(
            self.depth,
            record.left.is_some(),
            record.right.is_some(),
            &record.spans,
        )?;
        for child in [record.left, record.right].into_iter().flatten() {
            ensure!(
                child.store_id != self.reference.store_id || child.offset < self.reference.offset,
                "cyclic index node"
            );
            ensure!(
                self.stores.records.contains_key(&child.store_id),
                "missing child store"
            );
        }
        let make =
            |reference| make_lazy(reference, self.stores.clone(), self.depth.saturating_sub(1));
        Ok(NodeData {
            left: record.left.map(make),
            right: record.right.map(make),
            spans: record.spans,
        })
    }
}
fn make_lazy(reference: NodeRef, stores: Arc<StoreSet>, depth: u32) -> Arc<Node> {
    Arc::new(Node::lazy(LazyNode {
        reference,
        stores,
        depth,
    }))
}
fn record_bytes(data: &[u8], id: u64) -> Result<&[u8]> {
    ensure!(id > 0, "invalid node ID");
    let offset = usize::try_from(id - 1).context("node offset overflow")?;
    let prefix_end = offset.checked_add(4).context("node prefix overflow")?;
    let prefix = data
        .get(offset..prefix_end)
        .context("truncated node prefix")?;
    let length = u32::from_le_bytes(prefix.try_into().unwrap()) as usize;
    ensure!(length <= 1 << 20, "oversized index node");
    let end = prefix_end
        .checked_add(length)
        .context("node length overflow")?;
    data.get(prefix_end..end).context("truncated index node")
}
fn validate_shape(depth: u32, left: bool, right: bool, spans: &[Extent]) -> Result<()> {
    ensure!(
        if depth == 0 {
            !left && !right
        } else {
            spans.is_empty()
        },
        "invalid radix shape"
    );
    let mut end = 0;
    for span in spans {
        ensure!(span.length > 0 && span.offset >= end, "invalid leaf spans");
        end = span
            .offset
            .checked_add(span.length)
            .context("leaf span overflow")?;
        ensure!(end <= 64 * crate::PAGE_SIZE, "oversized leaf span");
        if let Address::Layer { offset, .. } = span.address {
            offset
                .checked_add(span.length)
                .context("source span overflow")?;
        }
    }
    Ok(())
}
impl StoredView {
    pub(crate) fn load(&self, directory: &Path) -> Result<ViewIndex> {
        match self {
            Self::Legacy(view) => {
                let mut view = view.clone();
                ensure!(
                    matches!(view.chunk_bits, 0 | 6),
                    "unsupported legacy index layout"
                );
                view.rebuild_layer_summary()?;
                Ok(view)
            }
            Self::Local(root) => {
                ensure!(
                    (root.format == 2 && root.chunk_bits == 0)
                        || (root.format == 3 && root.chunk_bits == 6),
                    "unsupported index format"
                );
                let legacy = directory.join("legacy-store.json");
                let mut stores = BTreeMap::new();
                let path = if legacy.exists() {
                    let record: StoreRecord = read_json(&legacy)?;
                    let path = store_path(directory, &record)?;
                    stores.insert(record.id, record);
                    path
                } else {
                    directory.join("nodes.data")
                };
                let mapping = NodeMapping::new(&File::open(path)?, None)?;
                let mut view = ViewIndex {
                    length: root.length,
                    root: load_local(root.root, mapping.bytes(), 52 - root.chunk_bits)?,
                    chunk_bits: root.chunk_bits,
                    native: false,
                    layer_bytes: Default::default(),
                    stores,
                    leases: Default::default(),
                };
                view.rebuild_layer_summary()?;
                Ok(view)
            }
            Self::Reference(root) => {
                ensure!(
                    root.format == 4 && matches!(root.chunk_bits, 0 | 6),
                    "unsupported index format"
                );
                ensure!(
                    root.root.is_some() || root.layers.is_empty(),
                    "empty root has layer references"
                );
                let layer_bytes: BTreeMap<_, _> = root.layers.iter().copied().collect();
                ensure!(
                    layer_bytes.len() == root.layers.len(),
                    "duplicate layer summary"
                );
                let total = layer_bytes.values().try_fold(0u64, |sum, &bytes| {
                    ensure!(bytes > 0, "empty layer summary");
                    sum.checked_add(bytes).context("layer summary overflow")
                })?;
                ensure!(total <= root.length, "layer summary exceeds view");
                let records: BTreeMap<_, _> = root
                    .stores
                    .iter()
                    .map(|record| (record.id, record.clone()))
                    .collect();
                ensure!(records.len() == root.stores.len(), "duplicate index store");
                let mut mappings = BTreeMap::new();
                fs::create_dir_all(directory.join("store-leases"))?;
                for record in records.values() {
                    let lease = Lock::shared(
                        &directory
                            .join("store-leases")
                            .join(format!("{}.lock", record.id)),
                    )?;
                    let file = File::open(store_path(directory, record)?)?;
                    mappings.insert(record.id, NodeMapping::new(&file, Some(lease))?);
                }
                let stores = Arc::new(StoreSet {
                    mappings,
                    records: Arc::new(records.clone()),
                    layers: layer_bytes.keys().copied().collect(),
                });
                let node = root
                    .root
                    .map(|reference| make_lazy(reference, stores, 52 - root.chunk_bits));
                if let Some(node) = &node {
                    node.data()?;
                    let saved = node.source.as_ref().unwrap().saved()?;
                    ensure!(
                        *saved.layers == layer_bytes.keys().copied().collect(),
                        "root layer summary differs from node"
                    );
                    ensure!(
                        saved.stores.keys().eq(records.keys()),
                        "root store summary differs from node"
                    );
                }
                Ok(ViewIndex {
                    length: root.length,
                    root: node,
                    chunk_bits: root.chunk_bits,
                    native: true,
                    layer_bytes,
                    stores: records,
                    leases: Default::default(),
                })
            }
        }
    }
    pub(crate) fn store_records(&self) -> Vec<StoreRecord> {
        match self {
            Self::Reference(root) => root.stores.clone(),
            _ => Vec::new(),
        }
    }
}
fn load_local(id: Option<u64>, bytes: &[u8], depth: u32) -> Result<Option<Arc<Node>>> {
    let Some(id) = id else { return Ok(None) };
    let record: LocalNode = serde_json::from_slice(record_bytes(bytes, id)?)?;
    ensure!(
        record.left.is_none_or(|child| child < id) && record.right.is_none_or(|child| child < id),
        "cyclic index node"
    );
    validate_shape(
        depth,
        record.left.is_some(),
        record.right.is_some(),
        &record.spans,
    )?;
    Ok(Some(Arc::new(Node::owned(NodeData {
        left: load_local(record.left, bytes, depth.saturating_sub(1))?,
        right: load_local(record.right, bytes, depth.saturating_sub(1))?,
        spans: record.spans,
    }))))
}

/// Freeze the prepared prefix, then give the catalog an empty writable store.
pub(crate) fn seal_prepared(
    directory: &Path,
    root: &StoredView,
) -> Result<Vec<(StoreRecord, PathBuf)>> {
    let _lock = Lock::exclusive(&directory.join("nodes.lock"))?;
    let own = own_store(directory)?;
    let records = root.store_records();
    fs::create_dir_all(directory.join("stores"))?;
    if records.iter().any(|record| record.id == own.id) {
        write_json(&directory.join("index-rotation.json"), &own)?;
        finish_rotation(directory)?;
    }
    records
        .into_iter()
        .map(|record| {
            let path = store_path(directory, &record)?;
            Ok((record, path))
        })
        .collect()
}
pub(crate) fn copy_root_stores(source: &Path, destination: &Path, root: &StoredView) -> Result<()> {
    fs::create_dir_all(destination.join("stores"))?;
    for record in root.store_records() {
        let source_file = store_path(source, &record)?;
        ensure!(
            fs::metadata(&source_file)?.permissions().mode() & 0o222 == 0,
            "branch source store must be sealed"
        );
        let target = destination
            .join("stores")
            .join(format!("{}.data", record.id));
        fs::hard_link(source_file, target)?;
    }
    sync_dir(&destination.join("stores"))?;
    let _lock = Lock::exclusive(&destination.join("nodes.lock"))?;
    own_store(destination)?;
    Ok(())
}
pub(crate) fn collect_stores(
    directory: &Path,
    retained: &std::collections::BTreeSet<u64>,
) -> Result<Vec<u64>> {
    let path = directory.join("stores");
    if !path.exists() {
        return Ok(Vec::new());
    }
    fs::create_dir_all(directory.join("store-leases"))?;
    let mut removed = Vec::new();
    for entry in fs::read_dir(&path)? {
        let entry = entry?;
        let Some(id) = entry
            .path()
            .file_stem()
            .and_then(|name| name.to_str())
            .and_then(|name| name.parse::<u64>().ok())
        else {
            continue;
        };
        if retained.contains(&id) {
            continue;
        }
        let Some(_lease) =
            Lock::try_exclusive(&directory.join("store-leases").join(format!("{id}.lock")))?
        else {
            continue;
        };
        fs::remove_file(entry.path())?;
        removed.push(id);
    }
    sync_dir(&path)?;
    Ok(removed)
}

struct NodeMapping {
    address: *mut libc::c_void,
    length: usize,
    _lease: Option<Lock>,
}
// Every mapping is read-only; its snapshot length and address remain fixed.
unsafe impl Send for NodeMapping {}
unsafe impl Sync for NodeMapping {}
impl NodeMapping {
    fn new(file: &File, lease: Option<Lock>) -> Result<Self> {
        let length = usize::try_from(file.metadata()?.len())?;
        let address = if length == 0 {
            std::ptr::null_mut()
        } else {
            let address = unsafe {
                libc::mmap(
                    std::ptr::null_mut(),
                    length,
                    libc::PROT_READ,
                    libc::MAP_PRIVATE,
                    file.as_raw_fd(),
                    0,
                )
            };
            if address == libc::MAP_FAILED {
                return Err(std::io::Error::last_os_error().into());
            }
            address
        };
        Ok(Self {
            address,
            length,
            _lease: lease,
        })
    }
    fn bytes(&self) -> &[u8] {
        if self.length == 0 {
            &[]
        } else {
            unsafe { std::slice::from_raw_parts(self.address.cast(), self.length) }
        }
    }
}
impl Drop for NodeMapping {
    fn drop(&mut self) {
        if self.length != 0 {
            unsafe {
                libc::munmap(self.address, self.length);
            }
        }
    }
}
