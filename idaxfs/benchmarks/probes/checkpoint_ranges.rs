//! Fixed 1 MiB, 4 KiB writes, one durable checkpoint after 1 or 100 passes.
use anyhow::{ensure, Result};
use incremental_dax::{
    catalog::LayerCatalog,
    overlay_upper::OverlayUpper,
    prepared::{Candidate, Identity},
    repository::ViewRepository,
    sources::PagePreparer,
    view::{Address, ViewIndex},
    PAGE_SIZE,
};
use serde_json::{json, Value};
use std::{fs, os::unix::fs::MetadataExt, path::Path, time::Instant};

async fn measure(root: &Path, passes: u64) -> Result<Value> {
    fs::create_dir(root)?;
    let length = 1 << 20;
    let mut upper = OverlayUpper::create(root.join("upper"), "ranges", 1, length, 256).await?;
    let catalog = LayerCatalog::new(root.join("catalog"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let identity: Identity = serde_json::from_value(serde_json::to_value(upper.identity())?)?;
    let mut candidate = Candidate::create(
        &catalog,
        "base",
        ViewIndex::chunked(length),
        identity.clone(),
        &upper.path(),
    )?;
    let record = root.join("prepared.json");
    let mut prepared = Value::Null;
    let mut consumed = 0;
    let mut prepared_chunks = 0;
    let mut prepared_runs = 0;
    let mut write_ms = 0.0;
    let mut layout_ms = 0.0;
    let mut first_state = Vec::new();
    let mut first_index = Vec::new();
    let mut first_slots = Vec::new();
    for pass in 0..passes {
        let bytes = [if pass % 2 == 0 { 0xa5 } else { 0 }; PAGE_SIZE as usize];
        let start = Instant::now();
        for logical in (0..length).step_by(PAGE_SIZE as usize) {
            upper.write_pages_coalesced(logical, &bytes).await?;
        }
        write_ms += start.elapsed().as_secs_f64() * 1000.0;
        if pass == 0 {
            upper.flush().await?;
            first_state = fs::read(root.join("upper/state.json"))?;
            first_index = fs::read(root.join("upper/upper.index"))?;
            first_slots = upper
                .delta()
                .iter()
                .map(|p| (p.logical, p.offset, p.allocation_generation))
                .collect();
        }
        let start = Instant::now();
        let chunks = upper.layout_since(consumed)?;
        if pass > 0 {
            ensure!(chunks.is_empty(), "overwrite scheduled layout work");
        }
        prepared_chunks += chunks.len();
        prepared_runs += chunks.iter().map(|c| c.runs.len()).sum::<usize>();
        if !chunks.is_empty() {
            prepared = candidate.advance(
                &repo,
                "base",
                consumed,
                upper.layout_revision(),
                serde_json::from_value(serde_json::to_value(chunks)?)?,
                &record,
            )?;
        }
        consumed = upper.layout_revision();
        layout_ms += start.elapsed().as_secs_f64() * 1000.0;
    }
    let start = Instant::now();
    let fence = upper.flush().await?;
    let final_flush_ms = start.elapsed().as_secs_f64() * 1000.0;
    ensure!(
        first_state == fs::read(root.join("upper/state.json"))?,
        "rewrite changed layout snapshot"
    );
    ensure!(
        first_index == fs::read(root.join("upper/upper.index"))?,
        "rewrite changed LSMT index"
    );
    ensure!(
        first_slots
            == upper
                .delta()
                .iter()
                .map(|p| (p.logical, p.offset, p.allocation_generation))
                .collect::<Vec<_>>(),
        "rewrite changed physical slots"
    );
    let payload = fs::metadata(upper.path())?;
    let writes = serde_json::to_value(upper.write_stats())?;
    let start = Instant::now();
    let sealed = upper.seal_compact(&fence).await?;
    let seal_ms = start.elapsed().as_secs_f64() * 1000.0;
    drop(upper);
    let result = candidate.publish(&catalog, &repo, "checkpoint", &identity, consumed, 2)?;
    let save = &result["save_detail"];
    ensure!(
        save["index"]["appended_nodes"] == 0,
        "publish appended prepared nodes"
    );
    drop(candidate);
    let repo = ViewRepository::new(catalog.clone())?;
    let restored = repo.load_view("checkpoint")?;
    let reader = PagePreparer::new(catalog.clone())?;
    let value = if passes % 2 == 1 { 0xa5 } else { 0 };
    for extent in restored.view().lookup(0, length)? {
        let Address::Layer { id, offset } = extent.address else {
            anyhow::bail!("missing saved slot")
        };
        ensure!(
            reader
                .read(id, offset, extent.length as usize)?
                .iter()
                .all(|b| *b == value),
            "snapshot contents differ"
        );
    }
    Ok(
        json!({"passes":passes, "range_bytes":length, "request_bytes":PAGE_SIZE,
        "checkpoints":1, "layout_revision":consumed, "prepared_chunks":prepared_chunks,
        "prepared_runs":prepared_runs, "write_sequence":fence.sequence, "durable_sequence":fence.sequence,
        "writes":writes, "payload_eof":payload.len(), "payload_allocated_bytes":payload.blocks() * 512,
        "valid_data_bytes":length, "lsmt_index_bytes":first_index.len(),
        "checkpoint_index_builds":1, "persistent_nodes":prepared["prepared_nodes"],
        "index_bytes":fs::metadata(catalog.root().join("nodes.data"))?.len(),
        "source_leases":1, "body_copy_bytes":sealed.body_copy_bytes,
        "write_ms":write_ms, "layout_ms":layout_ms, "final_flush_ms":final_flush_ms,
        "seal_ms":seal_ms, "save":save, "prepare_calls":prepared["prepare_calls"], "independent_readback":"PASS"}),
    )
}

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    ensure!(args.len() == 2, "usage: async-checkpoint-ranges OUTPUT");
    let output = Path::new(&args[1]);
    fs::create_dir(output)?;
    let rows = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?
        .block_on(async {
            let mut rows = Vec::new();
            for passes in [1, 100] {
                rows.push(measure(&output.join(format!("passes-{passes}")), passes).await?);
            }
            Ok::<_, anyhow::Error>(rows)
        })?;
    for key in [
        "layout_revision",
        "prepared_chunks",
        "prepared_runs",
        "payload_eof",
        "lsmt_index_bytes",
        "checkpoint_index_builds",
        "persistent_nodes",
        "index_bytes",
        "source_leases",
    ] {
        ensure!(
            rows[0][key] == rows[1][key],
            "{key} grew with overwrite count"
        );
    }
    let summary = json!({"result":"PASS", "cases":rows});
    fs::write(
        output.join("summary.json"),
        serde_json::to_vec_pretty(&summary)?,
    )?;
    println!("{}", serde_json::to_string_pretty(&summary)?);
    Ok(())
}
