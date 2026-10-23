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
    io::Write,
    os::unix::fs::FileExt,
    path::Path,
    sync::Arc,
};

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
}
#[derive(Serialize, Deserialize)]
struct StoredNode {
    left: Option<u64>,
    right: Option<u64>,
    spans: Vec<Extent>,
}

impl ViewIndex {
    pub(crate) fn persist(&self, directory: &Path) -> Result<StoredView> {
        let _lock = Lock::exclusive(&directory.join("nodes.lock"))?;
        let path = directory.join("nodes.data");
        let mut file = OpenOptions::new().create(true).append(true).open(&path)?;
        let root = save_node(&self.root, &mut file, &path)?;
        file.sync_all()?;
        crate::durable::sync_dir(directory)?;
        Ok(StoredView::Reference(StoredRoot {
            format: 2,
            length: self.length,
            root,
        }))
    }
}

fn save_node(node: &Option<Arc<Node>>, file: &mut File, path: &Path) -> Result<Option<u64>> {
    let Some(node) = node else { return Ok(None) };
    let mut saved = node.saved.lock().unwrap();
    if let Some(&id) = saved.get(path) {
        return Ok(Some(id));
    }
    let record = StoredNode {
        left: save_node(&node.left, file, path)?,
        right: save_node(&node.right, file, path)?,
        spans: node.spans.clone(),
    };
    let bytes = serde_json::to_vec(&record)?;
    let id = file
        .metadata()?
        .len()
        .checked_add(1)
        .context("index capacity")?;
    file.write_all(&(u32::try_from(bytes.len())?).to_le_bytes())?;
    file.write_all(&bytes)?;
    saved.insert(path.into(), id);
    Ok(Some(id))
}

impl StoredView {
    pub(crate) fn load(&self, directory: &Path) -> Result<ViewIndex> {
        let root = match self {
            Self::Legacy(view) => return Ok(view.clone()),
            Self::Reference(root) => root,
        };
        ensure!(root.format == 2, "unsupported index format");
        let path = directory.join("nodes.data");
        let file = File::open(&path)?;
        Ok(ViewIndex {
            length: root.length,
            root: load_node(root.root, &file, &path, 52)?,
        })
    }
}

fn load_node(id: Option<u64>, file: &File, path: &Path, depth: u32) -> Result<Option<Arc<Node>>> {
    let Some(id) = id else { return Ok(None) };
    ensure!(id > 0, "invalid node ID");
    let mut prefix = [0; 4];
    file.read_exact_at(&mut prefix, id - 1)?;
    let length = u32::from_le_bytes(prefix) as usize;
    ensure!(length <= 1 << 20, "oversized index node");
    let mut bytes = vec![0; length];
    file.read_exact_at(&mut bytes, id + 3)?;
    let record: StoredNode = serde_json::from_slice(&bytes)?;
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
            load_node(record.left, file, path, depth - 1)?
        },
        right: if depth == 0 {
            None
        } else {
            load_node(record.right, file, path, depth - 1)?
        },
        spans: record.spans,
        saved: Default::default(),
    };
    node.saved.lock().unwrap().insert(path.into(), id);
    Ok(Some(Arc::new(node)))
}
