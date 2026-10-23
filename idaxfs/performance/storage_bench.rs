//! Replay exactly the dirty logical pages captured by the real KVM benchmark.
//! This measures OverlayBD's storage backend, not a complete VM checkpoint.
use anyhow::{ensure, Result};
use overlaybd::{
    backend::local::LocalFile,
    index_file::{create_file_rw, open_files_ro, stack_files, LSMTFile, LayerInfo, RwLayout},
    virtual_file::VirtualFile,
};
use serde::Deserialize;
use std::{fs, os::unix::fs::FileExt, path::Path, sync::Arc, time::Instant};

#[derive(Deserialize)]
struct Change {
    logical: u64,
    offset: u64,
}

async fn upper(root: &Path, n: u64, size: u64, layout: RwLayout) -> Result<LSMTFile> {
    let data = Arc::new(LocalFile::new(root.join(format!("{n}.data")))?);
    let index = Arc::new(LocalFile::new(root.join(format!("{n}.index")))?);
    let mut info = LayerInfo::new(data, Some(index), size);
    info.rw_layout = layout;
    create_file_rw(info).await
}
fn ms(start: Instant) -> f64 {
    start.elapsed().as_secs_f64() * 1000.0
}

async fn bench(work: &Path, output: &Path, layout: RwLayout) -> Result<()> {
    fs::create_dir(output)?;
    // Reconstruct exactly the same published initial view, including prepared
    // and previously sealed fixture pages. Setup is outside the timed region.
    let manifest: serde_json::Value =
        serde_json::from_slice(&fs::read(work.join("store-fixture/view1.json"))?)?;
    let size = manifest["length"].as_u64().unwrap();
    let mut base = vec![0; size as usize];
    for extent in manifest["extents"].as_array().unwrap() {
        let start = extent["logical"].as_u64().unwrap() as usize;
        let end = start + extent["length"].as_u64().unwrap() as usize;
        fs::File::open(extent["path"].as_str().unwrap())?.read_exact_at(
            &mut base[start..end],
            extent["file_offset"].as_u64().unwrap(),
        )?;
    }
    let first = upper(output, 0, size, layout).await?;
    first.write_at(0, &base).await?;
    let (base_ro, _) = first.close_seal_and_reopen().await?;
    first.sync().await?;
    let mut lowers = base_ro.get_lower_files();
    let fresh = upper(output, 1, size, layout).await?;
    let lower = open_files_ro(&lowers).await?;
    let mut current = stack_files(&fresh, &lower, false).await?;
    let mut rows = Vec::new();
    for generation in 2.. {
        let txn = work.join(format!("checkpoint/txn-{generation}.json"));
        if !txn.exists() {
            break;
        }
        let state: serde_json::Value = serde_json::from_slice(&fs::read(txn)?)?;
        let changes: Vec<Change> = serde_json::from_value(state["changes"].clone())?;
        let data = fs::File::open(state["old_upper"].as_str().unwrap())?;
        let mut pages = Vec::new();
        for c in &changes {
            let mut bytes = [0_u8; 4096];
            data.read_exact_at(&mut bytes, c.offset)?;
            pages.push((c.logical, bytes));
        }
        let start = Instant::now();
        for (logical, bytes) in &pages {
            current.write_at(*logical, bytes).await?;
        }
        let write_ms = ms(start);
        let start = Instant::now();
        current.sync().await?;
        let flush_ms = ms(start);
        let start = Instant::now();
        let (sealed, _) = current.close_seal_and_reopen().await?;
        // Include durability of the newly appended seal index/trailer.
        current.sync().await?;
        let seal_ms = ms(start);
        lowers.extend(sealed.get_lower_files());
        let start = Instant::now();
        let next = upper(output, generation, size, layout).await?;
        let lower = open_files_ro(&lowers).await?;
        current = stack_files(&next, &lower, false).await?;
        current.sync().await?;
        fs::File::open(output)?.sync_all()?;
        let restack_ms = ms(start);
        for (logical, bytes) in &pages {
            ensure!(
                current.read_at(*logical, 4096).await?.as_ref() == bytes,
                "restack changed bytes"
            );
        }
        rows.push(
            serde_json::json!({"generation": generation, "dirty_pages": pages.len(),
            "write_ms": write_ms, "flush_ms": flush_ms, "seal_ms": seal_ms,
            "restack_ms": restack_ms, "checkpoint_ms": flush_ms + seal_ms + restack_ms}),
        );
    }
    println!(
        "{}",
        serde_json::json!({"result": "PASS", "layout": format!("{layout:?}"),
        "size": size, "rounds": rows, "scope": "storage backend only; no VM RAM snapshot, ublk or guest quiesce"})
    );
    Ok(())
}
fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    ensure!(args.len() == 4, "WORK OUTPUT log|hybrid");
    let layout = match args[3].as_str() {
        "log" => RwLayout::LogStructured,
        "hybrid" => RwLayout::HybridLogStructured,
        _ => anyhow::bail!("unknown layout"),
    };
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?
        .block_on(bench(Path::new(&args[1]), Path::new(&args[2]), layout))
}
