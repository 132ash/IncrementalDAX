//! CLI and line protocol for the shared resident publisher.
use anyhow::{ensure, Result};
use incremental_dax::publication::{branch_base, prepare_base, Changes, Request, Storage};
use std::{
    io::{self, BufRead, BufWriter, Write},
    path::Path,
    time::Instant,
};

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    if args.len() == 5 && args[1] == "--branch" {
        println!(
            "{}",
            branch_base(Path::new(&args[2]), &args[3], Path::new(&args[4]))?
        );
        return Ok(());
    }
    if (args.len() == 4 && args[1] == "--delete-view") || (args.len() == 3 && args[1] == "--gc") {
        let catalog = incremental_dax::catalog::LayerCatalog::new(&args[2])?;
        let repo = incremental_dax::repository::ViewRepository::new(catalog)?;
        if args[1] == "--delete-view" {
            repo.delete_view(&args[3])?;
            println!("{}", serde_json::json!({"deleted":args[3]}));
        } else {
            println!(
                "{}",
                serde_json::json!({"collected_layers":repo.collect()?})
            );
        }
        return Ok(());
    }
    if args.len() == 4 && args[1] == "--prepare-base" {
        println!("{}", prepare_base(Path::new(&args[2]), &args[3])?);
        return Ok(());
    }
    if args.len() == 3 && args[1] == "--worker" {
        let mut storage = Storage::new(Path::new(&args[2]))?;
        let mut output = BufWriter::with_capacity(64 * 1024, io::stdout().lock());
        for line in io::stdin().lock().lines() {
            let result = line
                .map_err(anyhow::Error::from)
                .and_then(|line| Ok(serde_json::from_str::<Request>(&line)?))
                .and_then(|request| storage.execute(request));
            let response = match result {
                Ok(mut value) => {
                    // The manifest is already durably published to output.
                    // The caller needs an acknowledgement, not a second copy
                    // of every extent through the worker's pipe.
                    if let Some(object) = value.as_object_mut() {
                        object.remove("extents");
                    }
                    serde_json::json!({"ok": value})
                }
                Err(error) => serde_json::json!({"error": format!("{error:#}")}),
            };
            serde_json::to_writer(&mut output, &response)?;
            output.write_all(b"\n")?;
            output.flush()?;
        }
        return Ok(());
    }
    ensure!(
        args.len() == 8 || (args.len() == 9 && args[8] == "--compact"),
        "usage: idax-control CATALOG BASE NEXT UPPER CHANGES GENERATION OUTPUT [--compact] | --worker CATALOG | --prepare-base CATALOG BASE"
    );
    let started = Instant::now();
    let mut storage = Storage::new(Path::new(&args[1]))?;
    let init_ns = started.elapsed().as_nanos() as u64;
    let started = Instant::now();
    let result = storage.execute(Request::Checkpoint {
        base: args[2].clone(),
        name: args[3].clone(),
        upper: args[4].clone().into(),
        changes: Changes::Path(args[5].clone().into()),
        generation: args[6].parse()?,
        output: args[7].clone().into(),
        compact: args.len() == 9,
    })?;
    let execute_ns = started.elapsed().as_nanos() as u64;
    let started = Instant::now();
    drop(storage);
    let teardown_ns = started.elapsed().as_nanos() as u64;
    println!(
        "{}",
        serde_json::json!({"init_ns":init_ns,"execute_ns":execute_ns,
        "teardown_ns":teardown_ns,"storage_ms":result["storage_ms"],"save_detail":result["save_detail"]})
    );
    Ok(())
}
