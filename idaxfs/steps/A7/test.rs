use incremental_dax::{
    branch::fork,
    catalog::LayerCatalog,
    instance::Instance,
    shared_pages::SharedPageStore,
    sources::PagePreparer,
    view::{Address, ViewIndex},
};
use std::{
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    sync::Arc,
};
#[test]
fn concurrent_branches_grandchild_and_delayed_start() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let path = tmp.path().join("image");
    let mut original = vec![b'A'; 4096];
    original.extend(vec![b'B'; 4096]);
    original.extend(vec![b'C'; 4096]);
    fs::write(&path, &original)?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("image", &path)?;
    let view = ViewIndex::empty(12288).apply(0, 12288, Address::Layer { id, offset: 0 })?;
    let store = SharedPageStore::new(Arc::new(PagePreparer::new(catalog)?));
    let mut parent = Instance::create(tmp.path().join("parent"), view.clone(), store.clone())?;
    parent.write(4096, b"B-prime")?;
    let snapshot = parent.seal()?;
    let object = store.acquire_view(&snapshot, 4096)?.region().clone();
    let inode = fs::metadata(&object.path)?.ino();
    let mut tasks = Vec::new();
    for index in 0..8 {
        let mut child = fork(
            &snapshot,
            store.clone(),
            tmp.path().join(format!("child-{index}")),
        )?;
        assert_eq!(fs::metadata(child.writable().path())?.len(), 0);
        assert!(child.view().shares_page_index(&snapshot, 1));
        let store = store.clone();
        tasks.push(std::thread::spawn(move || -> anyhow::Result<Instance> {
            let shared = store.acquire_view(child.view(), 4096)?;
            assert_eq!(fs::metadata(&shared.region().path)?.ino(), inode);
            assert_eq!(shared.region().offset, object.offset);
            child.write(8192, &[index])?;
            Ok(child)
        }));
    }
    parent.write(4096, b"parent!")?;
    let mut children: Vec<_> = tasks
        .into_iter()
        .map(|t| t.join().unwrap().unwrap())
        .collect();
    for (i, child) in children.iter().enumerate() {
        assert_eq!(child.read(8192, 1)?, [i as u8]);
        assert_eq!(child.read(4096, 7)?, b"B-prime");
    }
    let descendant = children[0].seal()?;
    let grandchild = fork(&descendant, store.clone(), tmp.path().join("grandchild"))?;
    assert_eq!(
        grandchild.view().lookup(0, 8192)?,
        snapshot.lookup(0, 8192)?
    );
    assert_eq!(
        fs::metadata(
            store
                .acquire_view(grandchild.view(), 4096)?
                .region()
                .path
                .clone()
        )?
        .ino(),
        inode
    );
    let delayed = fork(&snapshot, store, tmp.path().join("delayed"))?;
    assert_eq!(delayed.read(4096, 7)?, b"B-prime");
    assert_eq!(delayed.read(8192, 1)?, b"C");
    assert_eq!(parent.read(4096, 7)?, b"parent!");
    println!(
        "8 children + grandchild + delayed branch: static layer copies=0, shared inode unchanged"
    );
    Ok(())
}
