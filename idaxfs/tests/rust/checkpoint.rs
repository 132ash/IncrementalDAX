use incremental_dax::{
    catalog::LayerCatalog, checkpoint::SealFault, instance::Instance,
    shared_pages::SharedPageStore, sources::PagePreparer, view::ViewIndex,
};
use std::{
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    sync::Arc,
};
fn store(root: &std::path::Path) -> anyhow::Result<SharedPageStore> {
    Ok(SharedPageStore::new(Arc::new(PagePreparer::new(
        LayerCatalog::new(root.join("store"))?,
    )?)))
}

#[test]
fn reused_instance_directory_cannot_reuse_sealed_identity() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let store = store(tmp.path())?;
    let repo =
        incremental_dax::repository::ViewRepository::new(store.preparer().catalog().clone())?;
    let dir = tmp.path().join("reused");
    let mut first = Instance::create(&dir, ViewIndex::empty(4096), store.clone())?;
    first.write(0, &[1; 4096])?;
    let old = first.seal()?;
    repo.save_view("old", &old)?;
    drop(first);
    repo.forget_instance(&dir)?;
    fs::remove_dir_all(&dir)?;
    let mut second = Instance::create(&dir, ViewIndex::empty(4096), store.clone())?;
    second.write(0, &[2; 4096])?;
    let new = second.seal()?;
    assert_eq!(second.read(0, 4096)?, vec![2; 4096]);
    assert_eq!(store.acquire_view(&old, 0)?.map()?.bytes(), &[1; 4096]);
    assert_ne!(old.lookup(0, 4096)?, new.lookup(0, 4096)?);
    Ok(())
}

#[test]
fn empty_checkpoint_can_be_reopened() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let store = store(tmp.path())?;
    let dir = tmp.path().join("empty");
    let mut instance = Instance::create(&dir, ViewIndex::empty(8192), store.clone())?;
    let view = instance.seal()?;
    assert!(view.layer_ids().is_empty());
    drop(instance);
    let reopened = Instance::recover(&dir, store)?;
    assert_eq!(reopened.read(0, 8192)?, vec![0; 8192]);
    Ok(())
}
#[test]
fn seal_reuses_inode_and_preserves_old_views() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let store = store(tmp.path())?;
    let mut parent = Instance::create(
        tmp.path().join("parent"),
        ViewIndex::empty(12288),
        store.clone(),
    )?;
    parent.write(4096, b"first")?;
    let inode = fs::metadata(parent.writable().path())?.ino();
    let before = parent.read(0, 12288)?;
    let first = parent.seal()?;
    assert!(Instance::recover(parent.directory(), store.clone()).is_err());
    assert_eq!(parent.writable().page_count(), 0);
    assert_eq!(parent.read(0, 12288)?, before);
    let page = store.acquire_view(&first, 4096)?;
    assert_eq!(fs::metadata(&page.region().path)?.ino(), inode);
    assert_eq!(
        fs::metadata(&page.region().path)?.permissions().mode() & 0o222,
        0
    );
    parent.write(8192, b"second")?;
    let second = parent.seal()?;
    assert_eq!(first.lookup(4096, 4096)?, second.lookup(4096, 4096)?);
    assert_eq!(store.acquire_view(&first, 8192)?.map()?.bytes(), &[0; 4096]);
    parent.write(4096, b"later")?;
    assert_eq!(
        &store.acquire_view(&first, 4096)?.map()?.bytes()[..5],
        b"first"
    );
    assert_eq!(fs::metadata(&page.region().path)?.len(), 4096);
    Ok(())
}
#[test]
fn failure_boundaries_recover_whole_new_state() -> anyhow::Result<()> {
    for fault in [
        SealFault::AfterFlush,
        SealFault::AfterFreeze,
        SealFault::AfterRegister,
        SealFault::BeforePublish,
        SealFault::AfterPublish,
        SealFault::AfterUnlink,
    ] {
        let tmp = tempfile::tempdir()?;
        let store = store(tmp.path())?;
        let dir = tmp.path().join("instance");
        let mut instance = Instance::create(&dir, ViewIndex::empty(8192), store.clone())?;
        instance.write(101, b"payload")?;
        let expected = instance.read(0, 8192)?;
        assert!(instance.seal_with_fault(Some(fault)).is_err());
        if fault == SealFault::AfterFlush {
            assert_eq!(instance.read(0, 8192)?, expected);
            instance.seal()?;
        } else {
            assert!(instance.write(0, b"forbidden").is_err());
            assert!(instance.read(0, 1).is_err());
            drop(instance);
            instance = Instance::recover(&dir, store.clone())?;
        }
        assert_eq!(instance.read(0, 8192)?, expected, "{fault:?}");
        let old = instance.view().clone();
        instance.write(101, b"changed")?;
        assert_eq!(
            &store.acquire_view(&old, 0)?.map()?.bytes()[101..108],
            b"payload"
        );
        assert!(!dir.join("seal.json").exists());
    }
    Ok(())
}
#[test]
fn unchanged_seal_creates_no_layer() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let store = store(tmp.path())?;
    let mut instance =
        Instance::create(tmp.path().join("instance"), ViewIndex::empty(8192), store)?;
    let view = instance.seal()?;
    assert_eq!(view.node_count()?, 0);
    assert!(!tmp.path().join("store/catalog.json").exists());
    Ok(())
}
