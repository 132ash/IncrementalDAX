use anyhow::Result;
use incremental_dax::{
    catalog::LayerCatalog,
    export::ViewExport,
    repository::ViewRepository,
    shared_pages::SharedPageStore,
    sources::{LayerSource, PagePreparer},
    view::{Address, ViewIndex},
};
use std::{
    fs,
    os::unix::fs::{FileExt, MetadataExt, PermissionsExt},
    sync::Arc,
};

fn raw(c: &LayerCatalog, name: &str, bytes: &[u8]) -> Result<incremental_dax::catalog::LayerId> {
    let path = c.root().join(name);
    fs::write(&path, bytes)?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    c.register_layer(name, &path)
}
fn bytes(export: &ViewExport) -> Result<Vec<u8>> {
    let mut out = vec![0; export.manifest.length as usize];
    for e in &export.manifest.extents {
        fs::File::open(&e.path)?.read_exact_at(
            &mut out[e.logical as usize..(e.logical + e.length) as usize],
            e.file_offset,
        )?;
    }
    Ok(out)
}

#[test]
fn mixed_view_exports_only_live_ranges_and_keeps_objects_leased() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let c = LayerCatalog::new(tmp.path())?;
    let base = raw(&c, "base", &[b'A'; 16384])?;
    let delta = raw(&c, "delta", &[b'B'; 4096])?;
    let view = ViewIndex::empty(16384)
        .apply(
            0,
            16384,
            Address::Layer {
                id: base,
                offset: 0,
            },
        )?
        .apply(
            4096,
            4096,
            Address::Layer {
                id: delta,
                offset: 0,
            },
        )?;
    let store = SharedPageStore::new(Arc::new(PagePreparer::new(c.clone())?));
    let export = ViewExport::prepare(&store, &view, 1)?;
    assert_eq!(export.manifest.extents.len(), 3);
    assert_eq!(export.manifest.extents[2].length, 8192);
    for e in &export.manifest.extents {
        if e.page.layer == base {
            assert!(e.file_offset + e.length <= 4096 || e.file_offset >= 8192);
            assert_eq!(e.inode, fs::metadata(c.root().join("base"))?.ino());
        }
    }
    let mut expected = vec![b'A'; 16384];
    expected[4096..8192].fill(b'B');
    assert_eq!(bytes(&export)?, expected);
    let repo = ViewRepository::new(c)?;
    assert!(repo.collect()?.is_empty());
    drop(export);
    assert_eq!(repo.collect()?.len(), 2);
    Ok(())
}

struct Encoded;
impl LayerSource for Encoded {
    fn read(&self, offset: u64, length: usize) -> Result<Vec<u8>> {
        Ok((offset..offset + length as u64)
            .map(|n| (n % 251) as u8)
            .collect())
    }
}

#[test]
fn zero_composite_encoded_and_tail_pages_are_prepared_once() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let c = LayerCatalog::new(tmp.path())?;
    let base = raw(&c, "base", &[b'A'; 4096])?;
    let tail = raw(&c, "tail", &[b'T'; 512])?;
    let path = c.root().join("encoded");
    fs::write(&path, b"container")?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    let encoded = c.register_encoded("encoded", &path, 4096, "test-adapter")?;
    let preparer = Arc::new(PagePreparer::new(c.clone())?);
    preparer.attach(encoded, Arc::new(Encoded))?;
    let store = SharedPageStore::new(preparer);
    let view = ViewIndex::empty(16384)
        .apply(
            0,
            4096,
            Address::Layer {
                id: base,
                offset: 0,
            },
        )?
        .apply(
            512,
            512,
            Address::Layer {
                id: tail,
                offset: 0,
            },
        )?
        .apply(
            8192,
            4096,
            Address::Layer {
                id: encoded,
                offset: 0,
            },
        )?
        .apply(
            12288,
            512,
            Address::Layer {
                id: tail,
                offset: 0,
            },
        )?;
    let first = ViewExport::prepare(&store, &view, 1)?;
    let second = ViewExport::prepare(&store, &view, 2)?;
    for (a, b) in first.manifest.extents.iter().zip(&second.manifest.extents) {
        assert_eq!(
            (a.device, a.inode, a.file_offset),
            (b.device, b.inode, b.file_offset)
        );
        assert_eq!(a.length, 4096);
    }
    let data = bytes(&first)?;
    assert_eq!(&data[..512], &[b'A'; 512]);
    assert_eq!(&data[512..1024], &[b'T'; 512]);
    assert_eq!(&data[4096..8192], &[0; 4096]);
    assert_eq!(&data[8192..12288], &Encoded.read(0, 4096)?);
    assert_eq!(&data[12288..12800], &[b'T'; 512]);
    assert_eq!(&data[12800..], &[0; 3584]);
    let repo = ViewRepository::new(c)?;
    repo.save_view("export", &first.prepared_view()?)?;
    drop(first);
    drop(second);
    repo.collect()?;
    let reopened = ViewExport::prepare(&store, repo.load_view("export")?.view(), 3)?;
    assert_eq!(bytes(&reopened)?, data);
    Ok(())
}

#[test]
fn invalid_export_is_rejected() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let c = LayerCatalog::new(tmp.path())?;
    let store = SharedPageStore::new(Arc::new(PagePreparer::new(c.clone())?));
    assert!(ViewExport::prepare(&store, &ViewIndex::empty(0), 1).is_err());
    assert!(ViewExport::prepare(&store, &ViewIndex::empty(4095), 1).is_err());
    assert!(ViewExport::prepare(&store, &ViewIndex::empty(4096), 0).is_err());
    let id = raw(&c, "base", &[0; 4096])?;
    let view = ViewIndex::empty(4096).apply(0, 4096, Address::Layer { id, offset: 4096 })?;
    assert!(ViewExport::prepare(&store, &view, 1).is_err());
    Ok(())
}
