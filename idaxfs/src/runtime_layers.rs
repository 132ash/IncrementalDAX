//! One-time preparation of local OverlayBD layer stacks. Only incompatible
//! layers and their covered pages are rewritten; parent context is part of the
//! cache identity. Runtime readers never decompress or assemble partial pages.
use crate::{
    durable::{read_json, write_json, Lock},
    overlay_upper::OverlayUpper,
    PAGE_SIZE,
};
use anyhow::{ensure, Result};
use overlaybd::{
    backend::local::LocalFile,
    index::Segment,
    index_file::{open_files_ro, LSMTReadOnlyFile},
    virtual_file::VirtualFile,
    zfile::zfile_open_ro,
};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeSet,
    fs,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    sync::Arc,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum Encoding {
    Raw,
    Zfile,
}

#[derive(Clone, Debug)]
pub struct LayerInput {
    pub path: PathBuf,
    pub encoding: Encoding,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
struct Identity {
    device: u64,
    inode: u64,
    length: u64,
    mtime: i64,
    mtime_ns: i64,
    encoding: Encoding,
}

fn identity(input: &LayerInput) -> Result<Identity> {
    let m = fs::metadata(&input.path)?;
    ensure!(
        m.is_file() && m.mode() & 0o222 == 0,
        "import source must be a local immutable file"
    );
    Ok(Identity {
        device: m.dev(),
        inode: m.ino(),
        length: m.len(),
        mtime: m.mtime(),
        mtime_ns: m.mtime_nsec(),
        encoding: input.encoding,
    })
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct Cached {
    layout: u32,
    inputs: Vec<Identity>,
    path: PathBuf,
    output: Identity,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PreparedLayer {
    pub path: PathBuf,
    pub converted_pages: u64,
    pub reused: bool,
}

async fn source(input: &LayerInput) -> Result<Arc<dyn VirtualFile>> {
    let file: Arc<dyn VirtualFile> = Arc::new(LocalFile::open_ro(&input.path)?);
    Ok(match input.encoding {
        Encoding::Raw => file,
        Encoding::Zfile => Arc::new(zfile_open_ro(file, false).await?),
    })
}

/// Inputs are oldest first. Remote objects must first be made locally durable
/// by their transport owner. The cache is shared by instances, never per VM.
pub async fn prepare_stack(
    cache: impl AsRef<Path>,
    inputs: &[LayerInput],
) -> Result<Vec<PreparedLayer>> {
    ensure!(!inputs.is_empty(), "empty layer stack");
    fs::create_dir_all(cache.as_ref())?;
    let cache = fs::canonicalize(cache)?;
    let _lock = Lock::exclusive(&cache.join("prepare.lock"))?;
    let registry = cache.join("prepared.json");
    let mut entries: Vec<Cached> = if registry.exists() {
        read_json(&registry)?
    } else {
        vec![]
    };
    let mut ancestry = Vec::new();
    let mut original = Vec::new();
    let mut result = Vec::new();
    for input in inputs {
        ancestry.push(identity(input)?);
        let file = source(input).await?;
        let layer = LSMTReadOnlyFile::open(file.clone()).await?;
        let length = layer.size().await?;
        ensure!(
            length > 0 && length % PAGE_SIZE == 0 && length / 512 <= u32::MAX as u64,
            "runtime device must have page-aligned length"
        );
        let mut mappings = Vec::new();
        layer
            .index()
            .lookup(Segment::new(0, (length / 512) as u32), &mut mappings);
        original.push(file);
        if input.encoding == Encoding::Raw
            && mappings.iter().all(|m| {
                m.offset() % 8 == 0 && m.length() % 8 == 0 && (m.zeroed || m.moffset % 8 == 0)
            })
        {
            result.push(PreparedLayer {
                path: fs::canonicalize(&input.path)?,
                converted_pages: 0,
                reused: true,
            });
            continue;
        }
        if let Some(hit) = entries
            .iter()
            .find(|e| e.layout == 1 && e.inputs == ancestry)
        {
            ensure!(
                identity(&LayerInput {
                    path: hit.path.clone(),
                    encoding: Encoding::Raw
                })? == hit.output,
                "prepared layer identity changed"
            );
            LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(&hit.path)?)).await?;
            result.push(PreparedLayer {
                path: hit.path.clone(),
                converted_pages: 0,
                reused: true,
            });
            continue;
        }
        let pages: BTreeSet<u64> = mappings
            .iter()
            .flat_map(|m| m.offset() / 8..m.end().div_ceil(8))
            .collect();
        let merged = open_files_ro(&original).await?;
        let mut number = entries.len() as u64 + 1;
        while cache.join(format!("layer-{number}")).exists() {
            number += 1;
        }
        let mut upper = OverlayUpper::create(
            cache.join(format!("layer-{number}")),
            "runtime-import",
            1,
            length,
            256,
        )
        .await?;
        let owner = upper.identity().clone();
        for page in &pages {
            let bytes = merged.read_at(page * PAGE_SIZE, PAGE_SIZE as usize).await?;
            upper.write_page(&owner, page * PAGE_SIZE, &bytes).await?;
            upper.drain(256);
        }
        let fence = upper.flush().await?;
        let sealed = upper.seal(&fence, None).await?;
        // Revalidate inputs before publication; bytes and local object identity
        // are sufficient here, without adding a full-file digest pass.
        for (input, expected) in inputs.iter().zip(&ancestry) {
            ensure!(
                identity(input)? == *expected,
                "source changed during import"
            );
        }
        entries.push(Cached {
            layout: 1,
            inputs: ancestry.clone(),
            path: sealed.path.clone(),
            output: identity(&LayerInput {
                path: sealed.path.clone(),
                encoding: Encoding::Raw,
            })?,
        });
        write_json(&registry, &entries)?;
        result.push(PreparedLayer {
            path: sealed.path,
            converted_pages: pages.len() as u64,
            reused: false,
        });
    }
    Ok(result)
}
