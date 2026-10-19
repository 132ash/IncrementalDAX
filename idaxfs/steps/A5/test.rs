use incremental_dax::{
    catalog::LayerCatalog,
    instance::Instance,
    shared_pages::SharedPageStore,
    sources::PagePreparer,
    view::{Address, ViewIndex},
};
use std::{fs, os::unix::fs::PermissionsExt, sync::Arc};
fn setup(root: &std::path::Path) -> anyhow::Result<(ViewIndex, SharedPageStore)> {
    let catalog = LayerCatalog::new(root.join("store"))?;
    let path = root.join("base");
    fs::write(&path, vec![7; 12288])?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &path)?;
    Ok((
        ViewIndex::empty(12288).apply(0, 12288, Address::Layer { id, offset: 0 })?,
        SharedPageStore::new(Arc::new(PagePreparer::new(catalog)?)),
    ))
}
#[test]
fn page_cow_full_overwrite_and_isolation() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let (view, store) = setup(tmp.path())?;
    let mut a = Instance::create(tmp.path().join("a"), view.clone(), store.clone())?;
    let b = Instance::create(tmp.path().join("b"), view.clone(), store)?;
    a.write(4100, b"modified")?;
    assert_eq!(a.writable().page_count(), 1);
    assert_eq!(a.writable().copied_bytes(), 4096);
    assert_eq!(fs::metadata(a.writable().path())?.len(), 4096);
    a.write(4200, b"again")?;
    assert_eq!(a.writable().copied_bytes(), 4096);
    a.write(8192, &vec![9; 4096])?;
    assert_eq!(a.writable().copied_bytes(), 4096);
    assert_eq!(a.writable().page_count(), 2);
    assert_eq!(b.read(0, 12288)?, vec![7; 12288]);
    assert_eq!(a.read(0, 4096)?, vec![7; 4096]);
    assert!(a.writable().private_offset(0).is_none());
    assert_eq!(a.view().lookup(0, 4096)?, view.lookup(0, 4096)?);
    a.zero(4094, 4)?;
    assert_eq!(a.read(4092, 8)?, vec![7, 7, 0, 0, 0, 0, 7, 7]);
    assert_eq!(a.writable().copied_bytes(), 8192);
    a.flush()?;
    assert!(a.write(12287, b"xx").is_err());
    assert!(a.zero(u64::MAX, 1).is_err());
    println!("partial page COW=4096 bytes; repeat/full-page overwrite adds 0 COW bytes");
    Ok(())
}
#[test]
fn random_writes_and_zero_match_independent_bytes() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let (view, store) = setup(tmp.path())?;
    let mut a = Instance::create(tmp.path().join("a"), view, store)?;
    let mut expected = vec![7; 12288];
    let mut seed = 29u64;
    for turn in 0..500 {
        seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
        let start = (seed % 12288) as usize;
        let length = ((seed >> 18) % 5000).min((12288 - start) as u64) as usize;
        let value = if turn % 3 == 0 { 0 } else { (turn % 251) as u8 };
        if value == 0 {
            a.zero(start as u64, length as u64)?;
        } else {
            a.write(start as u64, &vec![value; length])?;
        }
        expected[start..start + length].fill(value);
        assert_eq!(a.read(0, 12288)?, expected, "turn {turn}");
    }
    assert_eq!(a.writable().page_count(), 3);
    assert!(a.writable().copied_bytes() <= 12288);
    Ok(())
}
