use incremental_dax::{
    catalog::LayerCatalog,
    sources::{FileRegion, PageId, PagePreparer},
    view::{Address, ViewIndex},
};
use std::{
    fs,
    os::unix::fs::{FileExt, MetadataExt, PermissionsExt},
};
fn read(r: &FileRegion) -> Vec<u8> {
    let mut b = vec![0; 4096];
    fs::File::open(&r.path)
        .unwrap()
        .read_exact_at(&mut b, r.offset)
        .unwrap();
    b
}
#[test]
fn raw_tail_composition_and_parent_identity() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let cat = LayerCatalog::new(tmp.path().join("store"))?;
    let mut ids = Vec::new();
    for (name, data) in [
        ("base", vec![1; 8192]),
        ("other", vec![2; 8192]),
        ("delta", vec![3; 512]),
        ("tail", vec![4; 4103]),
    ] {
        let path = tmp.path().join(name);
        fs::write(&path, data)?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
        ids.push(cat.register_layer(name, &path)?);
    }
    let prep = PagePreparer::new(cat.clone())?;
    let raw = prep.prepare_page(PageId {
        layer: ids[0],
        offset: 4096,
    })?;
    assert_eq!(raw.offset, 4096);
    assert_eq!(
        fs::metadata(&raw.path)?.ino(),
        fs::metadata(tmp.path().join("base"))?.ino()
    );
    let tail = read(&prep.prepare_page(PageId {
        layer: ids[3],
        offset: 4096,
    })?);
    assert_eq!(&tail[..7], &[4; 7]);
    assert!(tail[7..].iter().all(|v| *v == 0));
    let base = ViewIndex::empty(8192).apply(
        0,
        8192,
        Address::Layer {
            id: ids[0],
            offset: 0,
        },
    )?;
    let mixed = base
        .apply(
            512,
            512,
            Address::Layer {
                id: ids[2],
                offset: 0,
            },
        )?
        .apply(2048, 512, Address::Zero)?;
    let page = prep.prepare_view_page(&mixed, 0)?;
    let again = prep.prepare_view_page(&mixed.clone(), 0)?;
    assert_eq!(page.page, again.page);
    assert_eq!(page.path, again.path);
    let mut expected = vec![1; 4096];
    expected[512..1024].fill(3);
    expected[2048..2560].fill(0);
    assert_eq!(read(&page), expected);
    let other = mixed.apply(
        0,
        512,
        Address::Layer {
            id: ids[1],
            offset: 0,
        },
    )?;
    let different = prep.prepare_view_page(&other, 0)?;
    assert_ne!(different.page, page.page);
    assert_eq!(&read(&different)[..512], &[2; 512]);
    assert_eq!(prep.prepare_view_page(&mixed, 4096)?.page, raw.page);
    assert!(prep
        .prepare_page(PageId {
            layer: ids[0],
            offset: 1
        })
        .is_err());
    assert!(prep
        .prepare_page(PageId {
            layer: ids[0],
            offset: 8192
        })
        .is_err());
    Ok(())
}
