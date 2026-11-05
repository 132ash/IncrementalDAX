//! Append-only immutable radix nodes. IDs are file offsets, never hashes.
//! A root publication follows one nodes-file fsync; unchanged Arc nodes retain
//! their IDs. Unpublished records after a failed publication are harmless.
use crate::{
    durable::Lock,
    view::{Extent, Node, ViewIndex},
};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::{
    fs::{File, OpenOptions},
    io::{BufWriter, Write},
    os::fd::AsRawFd,
    path::Path,
    sync::Arc,
    time::Instant,
};

#[derive(Default, Serialize)]
pub struct IndexStats {
    pub appended_nodes: usize,
    pub append_ms: f64,
    pub sync_ms: f64,
    pub directory_ms: f64,
}

#[derive(Serialize, Deserialize)]
#[serde(untagged)]
pub(crate) enum StoredView {
    Reference(StoredRoot),
    Legacy(ViewIndex),
}
#[derive(Serialize, Deserialize)]
pub(crate) struct StoredRoot {
    format: u32,
    length: u64,
    root: Option<u64>,
    #[serde(default)]
    chunk_bits: u32,
}
#[derive(Serialize, Deserialize)]
struct StoredNode {
    left: Option<u64>,
    right: Option<u64>,
    spans: Vec<Extent>,
}

impl ViewIndex {
    pub(crate) fn persist(&self, directory: &Path) -> Result<StoredView> {
        self.persist_profiled(directory).map(|(view, _)| view)
    }
    pub(crate) fn persist_profiled(&self, directory: &Path) -> Result<(StoredView, IndexStats)> {
        let _lock = Lock::exclusive(&directory.join("nodes.lock"))?;
        let path = directory.join("nodes.data");
        let file = OpenOptions::new().create(true).append(true).open(&path)?;
        let mut offset = file.metadata()?.len();
        let mut file = BufWriter::with_capacity(64 * 1024, file);
        // Do not install cached node IDs until the append is durable. If a
        // buffered write or fsync fails, a live worker must retry the nodes.
        let mut saved = Vec::new();
        let start = Instant::now();
        let root = save_node(&self.root, &mut file, &path, &mut offset, &mut saved)?;
        file.flush()?;
        let mut stats = IndexStats {
            appended_nodes: saved.len(),
            append_ms: start.elapsed().as_secs_f64() * 1000.0,
            ..IndexStats::default()
        };
        let start = Instant::now();
        file.get_ref().sync_all()?;
        stats.sync_ms = start.elapsed().as_secs_f64() * 1000.0;
        // A previous attempt may have created the inode and then failed its
        // directory sync. Existence alone is not proof of a durable name.
        let start = Instant::now();
        crate::durable::sync_dir(directory)?;
        stats.directory_ms = start.elapsed().as_secs_f64() * 1000.0;
        for (node, id) in saved {
            node.saved.lock().unwrap().insert(path.clone(), id);
        }
        Ok((
            StoredView::Reference(StoredRoot {
                format: if self.chunk_bits == 0 { 2 } else { 3 },
                chunk_bits: self.chunk_bits,
                length: self.length,
                root,
            }),
            stats,
        ))
    }
}

fn save_node(
    node: &Option<Arc<Node>>,
    file: &mut BufWriter<File>,
    path: &Path,
    offset: &mut u64,
    pending: &mut Vec<(Arc<Node>, u64)>,
) -> Result<Option<u64>> {
    let Some(node) = node else { return Ok(None) };
    if let Some(&id) = node.saved.lock().unwrap().get(path) {
        return Ok(Some(id));
    }
    let record = StoredNode {
        left: save_node(&node.left, file, path, offset, pending)?,
        right: save_node(&node.right, file, path, offset, pending)?,
        spans: node.spans.clone(),
    };
    let bytes = serde_json::to_vec(&record)?;
    let id = offset.checked_add(1).context("index capacity")?;
    file.write_all(&(u32::try_from(bytes.len())?).to_le_bytes())?;
    file.write_all(&bytes)?;
    *offset = offset
        .checked_add(4 + bytes.len() as u64)
        .context("index capacity")?;
    pending.push((node.clone(), id));
    Ok(Some(id))
}

impl StoredView {
    pub(crate) fn load(&self, directory: &Path) -> Result<ViewIndex> {
        let root = match self {
            Self::Legacy(view) => return Ok(view.clone()),
            Self::Reference(root) => root,
        };
        ensure!(
            (root.format == 2 && root.chunk_bits == 0)
                || (root.format == 3 && root.chunk_bits == 6),
            "unsupported index format"
        );
        let path = directory.join("nodes.data");
        let file = File::open(&path)?;
        let mapping = NodeMapping::new(&file)?;
        Ok(ViewIndex {
            length: root.length,
            root: load_node(root.root, mapping.bytes(), &path, 52 - root.chunk_bits)?,
            chunk_bits: root.chunk_bits,
        })
    }
}

fn load_node(id: Option<u64>, data: &[u8], path: &Path, depth: u32) -> Result<Option<Arc<Node>>> {
    let Some(id) = id else { return Ok(None) };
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
    let bytes = data.get(prefix_end..end).context("truncated index node")?;
    let record: StoredNode = serde_json::from_slice(bytes)?;
    ensure!(
        record.left.is_none_or(|n| n < id) && record.right.is_none_or(|n| n < id),
        "cyclic index node"
    );
    ensure!(
        if depth == 0 {
            record.left.is_none() && record.right.is_none()
        } else {
            record.spans.is_empty()
        },
        "invalid radix shape"
    );
    let node = Node {
        left: if depth == 0 {
            None
        } else {
            load_node(record.left, data, path, depth - 1)?
        },
        right: if depth == 0 {
            None
        } else {
            load_node(record.right, data, path, depth - 1)?
        },
        spans: record.spans,
        saved: Default::default(),
        leases: Default::default(),
    };
    node.saved.lock().unwrap().insert(path.into(), id);
    Ok(Some(Arc::new(node)))
}

// nodes.data is append-only, including during GC. Map its current length once:
// old records cannot change or disappear, concurrent appends are outside this
// snapshot. This removes two pread syscalls per node without reading orphaned
// historical records. All offsets and lengths are checked before slicing.
struct NodeMapping {
    address: *mut libc::c_void,
    length: usize,
}
impl NodeMapping {
    fn new(file: &File) -> Result<Self> {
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
        Ok(Self { address, length })
    }
    fn bytes(&self) -> &[u8] {
        if self.length == 0 {
            return &[];
        }
        // The immutable mapping outlives this slice and every parser call.
        unsafe { std::slice::from_raw_parts(self.address.cast(), self.length) }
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
