//! Real common writer: compare bytes, syscalls and durable publication cost.
use anyhow::{ensure, Result};
use incremental_dax::durable::write_json_profiled;
use serde_json::{json, Value};
use std::{fs, path::Path, time::Instant};

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args_os().collect();
    ensure!(
        args.len() == 2 || args.len() == 3,
        "usage: probe NEW_DIRECTORY [CHANGES_JSON]"
    );
    let directory = Path::new(&args[1]);
    fs::create_dir(directory)?;
    let value: Value = if args.len() == 3 {
        serde_json::from_slice(&fs::read(&args[2])?)?
    } else {
        json!((0..65543u64)
            .map(|p| [p * 4096, (p + 1) * 4096])
            .collect::<Vec<_>>())
    };
    let mut expected = serde_json::to_vec(&value)?;
    expected.push(b'\n');
    let mut samples = Vec::new();
    for repeat in 0..3 {
        for capacity in if repeat % 2 == 0 {
            [0, 65536]
        } else {
            [65536, 0]
        } {
            let path = directory.join(format!("{repeat}-{capacity}.json"));
            let start = Instant::now();
            let stats = write_json_profiled(&path, &value, capacity)?;
            let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
            ensure!(fs::read(&path)? == expected, "serialized bytes differ");
            ensure!(
                stats.bytes == expected.len() as u64,
                "write byte count differs"
            );
            if capacity > 0 {
                ensure!(
                    stats.write_calls == stats.bytes.div_ceil(capacity as u64),
                    "unexpected buffered writes"
                );
            }
            samples.push(
                json!({"repeat":repeat,"capacity":capacity,"elapsed_ms":elapsed_ms,"writer":stats}),
            );
            fs::remove_file(path)?;
        }
    }
    println!(
        "{}",
        serde_json::to_string_pretty(
            &json!({"result":"PASS","rows":value.as_array().unwrap().len(),
        "bytes":expected.len(),"file_and_directory_syncs_per_save":2,"samples":samples})
        )?
    );
    Ok(())
}
