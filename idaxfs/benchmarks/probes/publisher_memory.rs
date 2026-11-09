//! Diagnose live allocations versus allocator-retained memory after preload.
use anyhow::{ensure, Result};
use incremental_dax::publication::{Request, Storage};
use serde_json::{json, Value};
use std::{fs, path::Path, time::Instant};

fn observed() -> Result<Value> {
    let info = unsafe { libc::mallinfo2() };
    let smaps = fs::read_to_string("/proc/self/smaps_rollup")?;
    let mut result = json!({"arena_bytes":info.arena,"live_heap_bytes":info.uordblks,
        "free_heap_bytes":info.fordblks,"mmap_bytes":info.hblkhd});
    for line in smaps.lines() {
        if let Some((name, value)) = line.split_once(':') {
            if value.trim().ends_with("kB") {
                result[name] =
                    (value.split_whitespace().next().unwrap().parse::<u64>()? * 1024).into();
            }
        }
    }
    Ok(result)
}

fn main() -> Result<()> {
    let directory = std::env::args().nth(1).expect("catalog path");
    let mut storage = Storage::new(Path::new(&directory))?;
    let before = observed()?;
    let start = Instant::now();
    let preload = storage.execute(Request::Preload {
        base: "view1".into(),
    })?;
    let preload_ms = start.elapsed().as_secs_f64() * 1000.0;
    let loaded = observed()?;
    let start = Instant::now();
    let trim_return = unsafe { libc::malloc_trim(0) };
    let trim_ms = start.elapsed().as_secs_f64() * 1000.0;
    let trimmed = observed()?;
    let repeated = storage.execute(Request::Preload {
        base: "view1".into(),
    })?;
    ensure!(preload["length"] == repeated["length"]);
    ensure!(preload["base_loads"].as_u64() == Some(1));
    ensure!(repeated["base_loads"].as_u64() == Some(0));
    println!(
        "{}",
        json!({"result":"PASS","before":before,"loaded":loaded,"trimmed":trimmed,
        "preload":preload,"repeated":repeated,"preload_ms":preload_ms,"trim_ms":trim_ms,"trim_return":trim_return})
    );
    Ok(())
}
