//! Test-only preparation of one common raw ext4 image as a standard LSMT layer.
use anyhow::{ensure, Result};
use incremental_dax::{
    catalog::LayerCatalog,
    export::ViewExport,
    overlay_upper::OverlayUpper,
    repository::ViewRepository,
    shared_pages::SharedPageStore,
    sources::PagePreparer,
    view::{Address, ViewIndex},
};
use std::{fs, io::Read, path::Path, sync::Arc};
fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    ensure!(
        args.len() == 3,
        "usage: idax-filesystem-fixture RAW DIRECTORY"
    );
    let root = Path::new(&args[2]);
    fs::create_dir(root)?;
    let length = fs::metadata(&args[1])?.len();
    let sealed = tokio::runtime::Runtime::new()?.block_on(async {
        let mut upper =
            OverlayUpper::create(root.join("base"), "base-import", 1, length, 256).await?;
        let mut input = fs::File::open(&args[1])?;
        let id = upper.identity().clone();
        for offset in (0..length).step_by(4096) {
            let mut bytes = [0; 4096];
            input.read_exact(&mut bytes)?;
            if bytes != [0; 4096] {
                upper.write_page(&id, offset, &bytes).await?;
                upper.drain(256);
            }
        }
        let fence = upper.flush().await?;
        upper.seal(&fence, None).await
    })?;
    let catalog = LayerCatalog::new(root.join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let layer = catalog.register_owned_layer(&sealed.path)?;
    let mut view = ViewIndex::empty(length);
    for page in sealed.pages {
        if let Some(offset) = page.offset {
            view = view.apply(
                page.logical,
                4096,
                Address::Layer {
                    id: layer.record().id,
                    offset,
                },
            )?;
        }
    }
    let store = SharedPageStore::new(Arc::new(PagePreparer::new(catalog.clone())?));
    let export = ViewExport::prepare_compact(&store, &view, 1)?;
    repo.save_view("view1", &export.prepared_view()?)?;
    incremental_dax::publication::prepare_base(catalog.root(), "view1")?;
    fs::write(
        root.join("manifest.json"),
        serde_json::to_vec(&export.compact_manifest())?,
    )?;
    Ok(())
}
