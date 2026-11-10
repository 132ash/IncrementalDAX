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
        args.len() == 4 || (args.len() == 5 && args[4] == "--manifest"),
        "usage: idax-read-view CATALOG NAME OUTPUT [--manifest]"
    );
    let catalog = LayerCatalog::new(&args[1])?;
    let root = ViewRepository::new(catalog.clone())?.load_view(&args[2])?;
    let pages = SharedPageStore::new(Arc::new(PagePreparer::new(catalog)?));
    let export = ViewExport::prepare(&pages, root.view(), 1)?;
    if args.len() == 5 {
        std::fs::write(&args[3], serde_json::to_vec(&export.manifest)?)?;
        return Ok(());
    }
    let mut output = File::create(&args[3])?;
    output.set_len(export.manifest.length)?;
    for extent in &export.manifest.extents {
        let mut input = File::open(&extent.path)?;
        input.seek(SeekFrom::Start(extent.file_offset))?;
        output.seek(SeekFrom::Start(extent.logical))?;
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
