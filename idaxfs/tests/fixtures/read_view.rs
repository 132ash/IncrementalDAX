//! Independently reopen a named durable root and materialize its bytes for tests.
use anyhow::{ensure, Result};
use incremental_dax::{
    catalog::LayerCatalog, export::ViewExport, repository::ViewRepository,
    shared_pages::SharedPageStore, sources::PagePreparer,
};
use std::{
    fs::File,
    io::{Read, Seek, SeekFrom, Write},
    sync::Arc,
};

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    ensure!(
        args.len() == 4 || (args.len() == 5 && matches!(args[4].as_str(), "--manifest" | "--compact-manifest")),
        "usage: idax-read-view CATALOG NAME OUTPUT [--manifest|--compact-manifest]"
    );
    let catalog = LayerCatalog::new(&args[1])?;
    let root = ViewRepository::new(catalog.clone())?.load_view(&args[2])?;
    let pages = SharedPageStore::new(Arc::new(PagePreparer::new(catalog)?));
    if args.len() == 5 {
        let bytes = if args[4] == "--compact-manifest" {
            serde_json::to_vec(&ViewExport::prepare_compact(&pages, root.view(), 1)?.compact_manifest())?
        } else {
            serde_json::to_vec(&ViewExport::prepare(&pages, root.view(), 1)?.manifest)?
        };
        std::fs::write(&args[3], bytes)?;
        return Ok(());
    }
    let export = ViewExport::prepare_compact(&pages, root.view(), 1)?;
    let mut output = File::create(&args[3])?;
    output.set_len(export.manifest.length)?;
    for extent in &export.manifest.extents {
        let mut input = File::open(&extent.path)?;
        input.seek(SeekFrom::Start(extent.file_offset))?;
        output.seek(SeekFrom::Start(extent.logical))?;
        if extent.repeat {
            let mut page = [0; 4096];
            input.read_exact(&mut page)?;
            // Test materialization may leave verified zero ranges sparse.
            // It does not change the source identities or product view index.
            if page == [0; 4096] { continue; }
            let mut buffer = vec![0; (1 << 20).min(extent.length as usize)];
            for chunk in buffer.chunks_exact_mut(4096) { chunk.copy_from_slice(&page); }
            let mut left = extent.length;
            while left > 0 {
                let count = buffer.len().min(left as usize);
                output.write_all(&buffer[..count])?;
                left -= count as u64;
            }
            continue;
        }
        let mut left = extent.length;
        let mut buffer = vec![0; (1 << 20).min(left as usize)];
        while left != 0 {
            let count = buffer.len().min(left as usize);
            input.read_exact(&mut buffer[..count])?;
            output.write_all(&buffer[..count])?;
            left -= count as u64;
        }
    }
    Ok(())
}
