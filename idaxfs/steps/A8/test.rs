use incremental_dax::{
    branch::fork,
    catalog::{LayerCatalog, LayerId},
    checkpoint::SealFault,
    instance::Instance,
    repository::ViewRepository,
    shared_pages::SharedPageStore,
    sources::{PageId, PagePreparer},
    view::ViewIndex,
};
use std::{fs, path::Path, process::Command, sync::Arc};
fn setup(root: &Path) -> anyhow::Result<(LayerCatalog, ViewRepository, SharedPageStore)> {
    let catalog = LayerCatalog::new(root.join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let store = SharedPageStore::new(Arc::new(PagePreparer::new(catalog.clone())?));
    Ok((catalog, repo, store))
}
#[test]
fn process_worker() -> anyhow::Result<()> {
    let Some(root) = std::env::var_os("DAX_A8_ROOT") else {
        return Ok(());
    };
    let root = Path::new(&root);
    let (_, repo, store) = setup(root)?;
    match std::env::var("DAX_A8_ACTION")?.as_str() {
        "save" => {
            let mut instance =
                Instance::create(root.join("writer"), ViewIndex::empty(12288), store)?;
            instance.write(4096, b"persistent bytes")?;
            let view = instance.seal()?;
            repo.save_view("snapshot", &view)?;
            fs::write(
                root.join("identity.json"),
                serde_json::to_vec(&view.lookup(4096, 4096)?)?,
            )?;
            drop(instance);
            repo.forget_instance(&root.join("writer"))?;
        }
        "load" => {
            let loaded = repo.load_view("snapshot")?;
            assert_eq!(
                serde_json::to_vec(&loaded.view().lookup(4096, 4096)?)?,
                fs::read(root.join("identity.json"))?
            );
            let mapping = store.acquire_view(loaded.view(), 4096)?.map()?;
            assert_eq!(&mapping.bytes()[..16], b"persistent bytes");
        }
        "crash" => {
            let mut instance =
                Instance::create(root.join("crashed"), ViewIndex::empty(8192), store)?;
            instance.write(3072, b"survives exit")?;
            assert!(instance
                .seal_with_fault(Some(SealFault::AfterRegister))
                .is_err());
            // No Rust Drop: exercise descriptor/lock release by process exit.
            std::process::exit(17);
        }
        _ => panic!("unknown worker action"),
    }
    Ok(())
}
fn child(root: &Path, action: &str) -> anyhow::Result<std::process::ExitStatus> {
    Ok(Command::new(std::env::current_exe()?)
        .args(["--exact", "process_worker"])
        .env("DAX_A8_ROOT", root)
        .env("DAX_A8_ACTION", action)
        .status()?)
}
#[test]
fn independent_process_restart_and_crashed_seal() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    assert!(child(tmp.path(), "save")?.success());
    assert!(child(tmp.path(), "load")?.success());
    assert_eq!(child(tmp.path(), "crash")?.code(), Some(17));
    let (_, repo, store) = setup(tmp.path())?;
    repo.collect()?;
    let instance = Instance::recover(tmp.path().join("crashed"), store)?;
    assert_eq!(instance.read(3072, 13)?, b"survives exit");
    Ok(())
}
#[test]
fn deletion_retains_children_mappings_and_durable_roots() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let (catalog, repo, store) = setup(tmp.path())?;
    let parent_dir = tmp.path().join("parent");
    let mut parent = Instance::create(&parent_dir, ViewIndex::empty(8192), store.clone())?;
    parent.write(0, b"ancestor")?;
    let view = parent.seal()?;
    let id = *view.layer_ids().iter().next().unwrap();
    repo.save_view("parent", &view)?;
    let child = fork(&view, store.clone(), tmp.path().join("child"))?;
    let mapping = store.acquire_view(&view, 0)?.map()?;
    let path = mapping.region().path.clone();
    assert!(repo.forget_instance(&parent_dir).is_err());
    drop(parent);
    repo.delete_view("parent")?;
    // Durable recovery root still owns the layer after process handles close.
    assert!(!repo.collect()?.contains(&id));
    repo.forget_instance(&parent_dir)?;
    assert!(!repo.collect()?.contains(&id));
    assert_eq!(child.read(0, 8)?, b"ancestor");
    drop(child);
    assert!(!repo.collect()?.contains(&id));
    assert_eq!(&mapping.bytes()[..8], b"ancestor");
    drop(mapping);
    assert_eq!(repo.collect()?, vec![id]);
    assert!(!path.exists());
    assert!(catalog.open_layer(id).is_err());
    assert_eq!(
        fs::read_dir(&parent_dir)?
            .filter_map(Result::ok)
            .filter(|e| e.file_name().to_string_lossy().starts_with("upper-"))
            .count(),
        1
    );
    Ok(())
}
#[test]
fn save_failure_keeps_old_view_and_open_races_gc() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let (catalog, repo, store) = setup(tmp.path())?;
    let dir = tmp.path().join("instance");
    let mut instance = Instance::create(&dir, ViewIndex::empty(8192), store.clone())?;
    instance.write(0, b"old")?;
    let old = instance.seal()?;
    repo.save_view("root", &old)?;
    instance.write(0, b"new")?;
    let new = instance.seal()?;
    assert!(repo.save_with_fault("root", &new, true).is_err());
    assert!(repo.save_with_fault("partial", &new, true).is_err());
    assert!(repo.load_view("partial").is_err());
    let root = repo.load_view("root")?;
    assert_eq!(
        &store.acquire_view(root.view(), 0)?.map()?.bytes()[..3],
        b"old"
    );
    drop(root);
    let id = *old.layer_ids().iter().next().unwrap();
    drop(instance);
    repo.forget_instance(&dir)?;
    let reader_repo = repo.clone();
    let reader_store = store.clone();
    let task = std::thread::spawn(move || {
        for _ in 0..100 {
            let handle = reader_repo.load_view("root").unwrap();
            assert_eq!(
                &reader_store
                    .acquire_view(handle.view(), 0)
                    .unwrap()
                    .map()
                    .unwrap()
                    .bytes()[..3],
                b"old"
            );
        }
    });
    for _ in 0..100 {
        repo.collect()?;
    }
    task.join().unwrap();
    let cat = catalog.clone();
    let task = std::thread::spawn(move || {
        for _ in 0..200 {
            if let Ok(layer) = cat.open_layer(id) {
                assert_eq!(layer.read(0, 3).unwrap(), b"old");
            }
        }
    });
    repo.delete_view("root")?;
    for _ in 0..100 {
        repo.collect()?;
    }
    task.join().unwrap();
    repo.collect()?;
    assert!(catalog.open_layer(id).is_err());
    Ok(())
}
#[test]
fn prepared_composite_can_be_recreated_with_same_identity() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let (_, repo, store) = setup(tmp.path())?;
    let view = ViewIndex::empty(4096);
    let first = store.acquire_view(&view, 0)?;
    let page = first.region().page;
    drop(first);
    assert_eq!(repo.collect()?, vec![page.layer]);
    let second = store.acquire_view(&view, 0)?;
    assert_eq!(second.region().page, page);
    assert_eq!(second.map()?.bytes(), &[0; 4096]);
    assert!(store
        .acquire(PageId {
            layer: LayerId(999),
            offset: 0
        })
        .is_err());
    Ok(())
}

#[test]
fn preparing_page_is_owned_until_handle_publication() -> anyhow::Result<()> {
    use incremental_dax::sources::LayerSource;
    use std::{
        os::unix::fs::PermissionsExt,
        sync::{mpsc, Barrier},
        time::Duration,
    };
    struct Slow {
        ready: mpsc::Sender<()>,
        release: Arc<Barrier>,
    }
    impl LayerSource for Slow {
        fn read(&self, _: u64, length: usize) -> anyhow::Result<Vec<u8>> {
            self.ready.send(())?;
            self.release.wait();
            Ok(vec![23; length])
        }
    }
    let tmp = tempfile::tempdir()?;
    let (catalog, repo, store) = setup(tmp.path())?;
    let source = tmp.path().join("source");
    fs::write(&source, b"remote descriptor")?;
    fs::set_permissions(&source, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_encoded("slow", &source, 4096, "test-slow")?;
    let (ready, wait_ready) = mpsc::channel();
    let release = Arc::new(Barrier::new(2));
    store.preparer().attach(
        id,
        Arc::new(Slow {
            ready,
            release: release.clone(),
        }),
    )?;
    let task = std::thread::spawn(move || {
        store
            .acquire(PageId {
                layer: id,
                offset: 0,
            })
            .unwrap()
    });
    wait_ready.recv_timeout(Duration::from_secs(5))?;
    let (done, wait_done) = mpsc::channel();
    let collector = repo.clone();
    let gc = std::thread::spawn(move || {
        done.send(collector.collect().unwrap()).unwrap();
    });
    // A13 keeps an object lease across the slow read, not the global GC lock.
    assert!(!wait_done
        .recv_timeout(Duration::from_secs(5))?
        .contains(&id));
    release.wait();
    let handle = task.join().unwrap();
    gc.join().unwrap();
    let mapping = handle.map()?;
    assert_eq!(mapping.bytes(), &[23; 4096]);
    drop(mapping);
    assert!(repo.collect()?.contains(&id));
    Ok(())
}
