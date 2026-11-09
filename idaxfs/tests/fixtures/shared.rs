//! Build real ext4 views and export their page sources.
use anyhow::{ensure, Result};
use incremental_dax::{
    catalog::LayerCatalog,
    export::ViewExport,
    instance::Instance,
    repository::ViewRepository,
    shared_pages::SharedPageStore,
    sources::PagePreparer,
    view::{Address, ViewIndex},
};
use std::{
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::Path,
    sync::Arc,
};

fn compressed_layer(
    root: &Path,
    catalog: &LayerCatalog,
) -> Result<incremental_dax::catalog::LayerId> {
    use overlaybd::{
        backend::local::LocalFile,
        virtual_file::VirtualFile,
        zfile::{zfile_compress, CompressArgs, CompressOptions},
    };
    let plain = root.join("decoded-input");
    let zipped = root.join("input.zfile");
    fs::write(&plain, [b'Z'; 4096])?;
    let runtime = tokio::runtime::Runtime::new()?;
    runtime.block_on(async {
        let source = Arc::new(LocalFile::open_ro(&plain)?);
        let target = Arc::new(LocalFile::open_rw(&zipped, true)?);
        zfile_compress(
            source,
            target.clone(),
            &CompressArgs::new(CompressOptions::new(CompressOptions::LZ4, 4096, 0)),
        )
        .await?;
        target.sync().await?;
        anyhow::Ok(())
    })?;
    fs::remove_file(plain)?;
    fs::set_permissions(&zipped, fs::Permissions::from_mode(0o444))?;
    catalog.register_encoded("compressed-page", &zipped, 4096, "zfile")
}

fn save(
    root: &Path,
    name: &str,
    store: &SharedPageStore,
    view: &ViewIndex,
    generation: u64,
) -> Result<()> {
    let export = ViewExport::prepare(store, view, generation)?;
    ViewRepository::new(store.preparer().catalog().clone())?
        .save_view(name, &export.prepared_view()?)?;
    if name == "view1" {
        incremental_dax::publication::prepare_base(store.preparer().catalog().root(), name)?;
    }
    fs::write(
        root.join(format!("{name}.json")),
        serde_json::to_vec_pretty(&export.manifest)?,
    )?;
    Ok(())
}

fn seal_and_save(
    root: &Path,
    name: &str,
    store: &SharedPageStore,
    instance: &mut Instance,
    generation: u64,
    logical: u64,
) -> Result<()> {
    let upper = fs::metadata(instance.writable().path())?;
    let private_pages = instance.writable().page_count();
    let cow_bytes = instance.writable().copied_bytes();
    let view = instance.seal()?;
    let region = store.acquire_view(&view, logical)?;
    ensure!(
        fs::metadata(&region.region().path)?.ino() == upper.ino(),
        "seal copied data"
    );
    save(root, name, store, &view, generation)?;
    let stats = serde_json::json!({
        "sealed_inode": upper.ino(), "upper_data_bytes": upper.len(),
        "private_pages_before": private_pages, "private_pages_after": instance.writable().page_count(),
        "cow_read_bytes": cow_bytes, "seal_body_copy_bytes": 0,
        // durable::write_json writes the complete published view exactly once.
        "published_index_bytes": fs::metadata(instance.directory().join("published.json"))?.len(),
        "prepared_index_bytes": fs::metadata(store.preparer().catalog().root().join(format!("views/{name}.json")))?.len(),
        "manifest_bytes": fs::metadata(root.join(format!("{name}.json")))?.len(),
    });
    fs::write(
        root.join(format!("{name}-costs.json")),
        serde_json::to_vec_pretty(&stats)?,
    )?;
    println!("A9_SEAL_COSTS {stats}");
    Ok(())
}

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    ensure!(
        args.len() >= 3,
        "usage: idax-shared-fixture create|append|gc DIRECTORY [BASE BLOCK1 BLOCK2 BLOCK3 BLOCK4 BLOCK5]"
    );
    let root = Path::new(&args[2]);
    fs::create_dir_all(root)?;
    let catalog = LayerCatalog::new(root.join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let store = SharedPageStore::new(Arc::new(PagePreparer::new(catalog.clone())?));
    match args[1].as_str() {
        "create" => {
            ensure!(
                args.len() == 9,
                "create requires BASE BLOCK1 BLOCK2 BLOCK3 BLOCK4 BLOCK5"
            );
            let base = Path::new(&args[3]);
            let size = fs::metadata(base)?.len();
            fs::set_permissions(base, fs::Permissions::from_mode(0o444))?;
            let id = catalog.register_layer("ext4-base", base)?;
            let tail = root.join("tail.data");
            fs::write(&tail, [b'T'; 512])?;
            fs::set_permissions(&tail, fs::Permissions::from_mode(0o444))?;
            let tail_id = catalog.register_layer("short-tail", &tail)?;
            let compressed = compressed_layer(root, &catalog)?;
            let view = ViewIndex::empty(size)
                .apply(0, size, Address::Layer { id, offset: 0 })?
                .apply(size - 4096, 4096, Address::Zero)?
                .apply(
                    args[6].parse::<u64>()? * 4096 + 512,
                    512,
                    Address::Layer {
                        id: tail_id,
                        offset: 0,
                    },
                )?
                .apply(
                    args[7].parse::<u64>()? * 4096,
                    4096,
                    Address::Layer {
                        id: compressed,
                        offset: 0,
                    },
                )?
                .apply(args[8].parse::<u64>()? * 4096, 4096, Address::Zero)?
                .apply(
                    args[8].parse::<u64>()? * 4096,
                    512,
                    Address::Layer {
                        id: tail_id,
                        offset: 0,
                    },
                )?;
            let mut instance = Instance::create(root.join("instance"), view, store.clone())?;
            let offset: u64 = args[4].parse::<u64>()? * 4096;
            instance.write(offset, &[b'C'; 4096])?;
            seal_and_save(root, "view1", &store, &mut instance, 1, offset)?;
            fs::write(root.join("next-block"), &args[5])?;
        }
        "append" => {
            let mut instance = Instance::recover(root.join("instance"), store.clone())?;
            let offset = fs::read_to_string(root.join("next-block"))?.parse::<u64>()? * 4096;
            instance.write(offset, &[b'D'; 4096])?;
            seal_and_save(root, "view2", &store, &mut instance, 2, offset)?;
        }
        "gc" => {
            for name in ["view1", "view2"] {
                if catalog.root().join(format!("views/{name}.json")).exists() {
                    repo.delete_view(name)?;
                }
            }
            repo.forget_instance(&root.join("instance"))?;
            println!("collected={:?}", repo.collect()?);
        }
        _ => anyhow::bail!("unknown operation"),
    }
    Ok(())
}
