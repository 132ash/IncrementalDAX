//! Reuse the native storage implementation without depending on AgentENV's
//! server crate (and therefore without a workspace dependency cycle).
#[path = "../../../idaxfs/src/bin/support/native.rs"]
mod native;

// Exercise the lifecycle collector without linking the HTTP server test suite.
#[cfg(test)]
#[allow(dead_code)]
#[path = "../agentenv/native_gc.rs"]
mod native_gc_tests;

#[cfg(test)]
mod compact_tests;

use anyhow::{ensure, Result};
use overlaybd::image_service::ImageService;
use std::path::Path;

fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    ensure!(
        !args.is_empty(),
        "expected native-* or materialize GLOBAL IMAGE DIRECTORY SIZE"
    );
    if args[0] == "size" {
        ensure!(args.len() == 3, "size GLOBAL IMAGE");
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        return runtime.block_on(async {
            let service = ImageService::from_config_path(&args[1]).await?;
            println!(
                "{}",
                service.create_image_file(&args[2]).await?.size_bytes()
            );
            Ok(())
        });
    }
    if args[0] == "materialize" {
        ensure!(args.len() == 5, "materialize GLOBAL IMAGE DIRECTORY SIZE");
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()?;
        return runtime.block_on(async {
            let service = ImageService::from_config_path(&args[1]).await?;
            let image = service.create_image_file(&args[2]).await?;
            let result = image
                .materialize_native_base(Path::new(&args[3]), args[4].parse()?)
                .await?;
            println!("{}", result);
            Ok(())
        });
    }
    native::main(&args)?;
    if args[0].starts_with("native-init") {
        let path = Path::new(&args[1]).join("global.json");
        let mut global: serde_json::Value = serde_json::from_slice(&std::fs::read(&path)?)?;
        global["ioEngine"] = 2.into();
        std::fs::write(&path, serde_json::to_vec(&global)?)?;
        std::fs::File::open(path)?.sync_all()?;
    }
    Ok(())
}
