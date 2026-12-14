//! Reuse the native storage implementation without depending on AgentENV's
//! server crate (and therefore without a workspace dependency cycle).
#[path = "../../build/integrated/native-support/native.rs"]
mod native;
mod combined;

// Exercise the lifecycle collector without linking the HTTP server test suite.
#[cfg(test)]
#[allow(dead_code)]
#[path = "../agentenv/native_gc.rs"]
mod native_gc;
#[cfg(test)]
use native_gc as native_gc_tests;

#[cfg(test)]
#[allow(dead_code)]
#[path = "../agentenv/broker.rs"]
mod broker;
#[cfg(test)]
#[allow(dead_code)]
#[path = "../agentenv/fork_timing.rs"]
mod fork_timing;
// The local protocol tests do not change process privileges. Production uses
// AgentENV's existing capability-scoped launcher (also for short native jobs).
#[cfg(test)]
mod privileges {
    pub async fn spawn_tokio_command_scoped<F>(mut command: tokio::process::Command, _: &'static [i32], before: F) -> std::io::Result<tokio::process::Child>
    where F: FnOnce() -> std::io::Result<()> + Send + 'static {
        before()?;
        command.kill_on_drop(true).spawn()
    }
}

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
    if args[0] == "native-serve-hybrid" {
        return native::serve_hybrid(combined::parse(&args)?);
    }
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
