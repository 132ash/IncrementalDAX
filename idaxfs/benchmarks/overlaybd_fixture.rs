//! Pack a raw test filesystem or materialize a sealed OverlayBD stack for checking.
use anyhow::{ensure, Result};
use overlaybd::{
    backend::local::LocalFile,
    index_file::{create_file_rw, open_files_ro, LayerInfo},
    virtual_file::VirtualFile,
};
use std::{fs, path::Path, sync::Arc};

async fn run(args: &[String]) -> Result<()> {
    ensure!(
        args.len() >= 4,
        "pack RAW DIRECTORY | unpack OUTPUT LAYER..."
    );
    if args[1] == "pack" {
        let root = Path::new(&args[3]);
        fs::create_dir_all(root)?;
        let bytes = fs::read(&args[2])?;
        let data = Arc::new(LocalFile::new(root.join("base.data"))?);
        let index = Arc::new(LocalFile::new(root.join("base.index"))?);
        let upper = create_file_rw(LayerInfo::new(data, Some(index), bytes.len() as u64)).await?;
        upper.write_at(0, &bytes).await?;
        upper.close_seal_and_reopen().await?;
        upper.sync().await?;
        fs::write(
            root.join("image.json"),
            serde_json::to_vec_pretty(&serde_json::json!({
                "lowers": [{"file": root.join("base.data")}], "upper": {},
                "resultFile": root.join("result.txt")
            }))?,
        )?;
    } else {
        ensure!(args[1] == "unpack", "unknown mode");
        let files: Vec<Arc<dyn VirtualFile>> = args[3..]
            .iter()
            .map(|p| Ok(Arc::new(LocalFile::open_ro(p)?) as Arc<dyn VirtualFile>))
            .collect::<Result<_>>()?;
        let view = open_files_ro(&files).await?;
        let size = view.size().await?;
        fs::write(&args[2], view.read_at(0, size as usize).await?)?;
    }
    Ok(())
}
fn main() -> Result<()> {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?
        .block_on(run(&std::env::args().collect::<Vec<_>>()))
}
