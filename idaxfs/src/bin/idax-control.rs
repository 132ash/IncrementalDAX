//! Small host storage adapter. The controller revokes all external writers
//! before invoking seal; this tool never claims chmod can revoke a QEMU fd.
use anyhow::{ensure, Result};
use incremental_dax::{
    catalog::LayerCatalog, repository::ViewRepository, view::Address, PAGE_SIZE,
};
use serde::Deserialize;
use std::{fs, os::unix::fs::MetadataExt, path::Path, time::Instant};

#[derive(Deserialize)]
struct Change {
    logical: u64,
    offset: u64,
}
fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    ensure!(
        args.len() == 8,
        "usage: idax-control CATALOG BASE_NAME NEXT_NAME UPPER CHANGES GENERATION OUTPUT"
    );
    let started = Instant::now();
    let catalog = LayerCatalog::new(&args[1])?;
    let repo = ViewRepository::new(catalog.clone())?;
    let base = repo.load_view(&args[2])?;
    let load_ms = started.elapsed().as_secs_f64() * 1000.0;
    let register_start = Instant::now();
    let path = fs::canonicalize(&args[4])?;
    let meta = fs::metadata(&path)?;
    ensure!(
        meta.mode() & 0o222 == 0,
        "writer must be revoked before seal"
    );
    let changes: Vec<Change> = serde_json::from_slice(&fs::read(&args[5])?)?;
    let generation: u64 = args[6].parse()?;
    ensure!(
        generation > 0 && !changes.is_empty(),
        "invalid generation/empty checkpoint"
    );
    let mut previous = None;
    let mut slots = std::collections::BTreeSet::new();
    for c in &changes {
        ensure!(
            (c.logical | c.offset) % PAGE_SIZE == 0
                && c.logical < base.view().len()
                && c.offset
                    .checked_add(PAGE_SIZE)
                    .is_some_and(|end| end <= meta.len())
                && previous.is_none_or(|p| p < c.logical)
                && slots.insert(c.offset),
            "invalid private page index"
        );
        previous = Some(c.logical);
    }
    // No manifest can reach the VMM until this tool has published it. A retry
    // before that point may reserve a new ID; pathname/inode reuse must never
    // select an earlier object, and GC must not race registration with pinning.
    let layer = catalog.register_owned_layer(&path)?;
    let id = layer.record().id;
    let register_ms = register_start.elapsed().as_secs_f64() * 1000.0;
    let apply_start = Instant::now();
    let mut view = base.view().clone();
    let before = fs::metadata(catalog.root().join("nodes.data"))
        .map(|m| m.len())
        .unwrap_or(0);
    let mut extents = Vec::new();
    for c in &changes {
        view = view.apply(
            c.logical,
            PAGE_SIZE,
            Address::Layer {
                id,
                offset: c.offset,
            },
        )?;
        extents.push(
            serde_json::json!({"logical": c.logical, "length": PAGE_SIZE,
            "page": {"layer": id.0, "offset": c.offset}, "path": layer.record().path,
            "file_offset": c.offset, "device": meta.dev(), "inode": meta.ino()}),
        );
    }
    let apply_ms = apply_start.elapsed().as_secs_f64() * 1000.0;
    let save_start = Instant::now();
    repo.save_view(&args[3], &view)?;
    let save_ms = save_start.elapsed().as_secs_f64() * 1000.0;
    let index_bytes = fs::metadata(catalog.root().join("nodes.data"))?.len() - before;
    let result = serde_json::json!({"version": 1, "delta": true, "catalog": catalog.root(),
        "generation": generation, "length": view.len(), "extents": extents,
        "sealed_layer": id.0, "index_append_bytes": index_bytes, "body_copy_bytes": 0,
        "storage_ms": {"load": load_ms, "register": register_ms, "apply": apply_ms, "save": save_ms}});
    let output = Path::new(&args[7]);
    let pending = output.with_extension("pending");
    let mut file = fs::File::create(&pending)?;
    serde_json::to_writer(&mut file, &result)?;
    file.sync_all()?;
    fs::rename(pending, output)?;
    fs::File::open(output.parent().unwrap())?.sync_all()?;
    Ok(())
}
