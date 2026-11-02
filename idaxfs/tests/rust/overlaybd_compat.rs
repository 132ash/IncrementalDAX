use incremental_dax::{
    catalog::LayerCatalog,
    sources::{
        overlay::{import_mappings, OverlaySource},
        PagePreparer,
    },
};
use overlaybd::{
    backend::local::LocalFile,
    index::Segment,
    index_file::{LSMTFile, LSMTReadOnlyFile},
    virtual_file::VirtualFile,
    zfile::{zfile_compress, zfile_open_ro, CompressArgs, CompressOptions},
};
use std::{
    fs,
    os::unix::fs::{FileExt, PermissionsExt},
    sync::Arc,
};

#[test]
fn real_commit_and_compressed_commit_match_agentenv_reader() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let runtime = tokio::runtime::Runtime::new()?;
    let commit = tmp.path().join("input.commit");
    let compressed = tmp.path().join("compressed.commit");
    runtime.block_on(async {
        let data = Arc::new(LocalFile::open_rw(tmp.path().join("upper"), true)?);
        let index = Arc::new(LocalFile::open_rw(tmp.path().join("index"), true)?);
        let upper = LSMTFile::create(data, Some(index), 8192, false).await?;
        upper.write_at(0, &vec![9; 4096]).await?;
        upper.write_at(512, &vec![7; 512]).await?;
        upper.write_at(4096, &vec![8; 4096]).await?;
        let dst = Arc::new(LocalFile::open_rw(&commit, true)?);
        upper.commit(dst.clone()).await?;
        dst.sync().await?;
        let zipped = Arc::new(LocalFile::open_rw(&compressed, true)?);
        zfile_compress(
            dst,
            zipped.clone(),
            &CompressArgs::new(CompressOptions::new(CompressOptions::LZ4, 4096, 0)),
        )
        .await?;
        zipped.sync().await?;
        anyhow::Ok(())
    })?;
    let cat = LayerCatalog::new(tmp.path().join("store"))?;
    let prep = PagePreparer::new(cat.clone())?;
    for (path, encoding) in [(&commit, "raw"), (&compressed, "zfile")] {
        fs::set_permissions(path, fs::Permissions::from_mode(0o444))?;
        let (source, ro, length) = runtime.block_on(async {
            let local: Arc<dyn VirtualFile> = Arc::new(LocalFile::open_ro(path)?);
            let source: Arc<dyn VirtualFile> = if encoding == "raw" {
                local
            } else {
                Arc::new(zfile_open_ro(local, false).await?)
            };
            let length = source.size().await?;
            let ro = LSMTReadOnlyFile::open(source.clone()).await?;
            anyhow::Ok((source, ro, length))
        })?;
        let id = cat.register_encoded(encoding, path, length, encoding)?;
        // A fresh reader has no adapter attachment or runtime state to inherit.
        let reopened = PagePreparer::new(cat.clone())?;
        assert_eq!(
            reopened.read(id, 0, 512)?,
            runtime.block_on(source.read_at(0, 512))?.to_vec()
        );
        if encoding != "raw" {
            prep.attach(id, Arc::new(OverlaySource::new(source)?))?;
        }
        let mut mappings = Vec::new();
        ro.index().lookup(Segment::new(0, 16), &mut mappings);
        let view = import_mappings(8192, &mappings, &[id])?;
        let reference = runtime.block_on(ro.read_at(0, 8192))?;
        assert_eq!(&reference[512..1024], &[7; 512]);
        for offset in [0, 4096] {
            let page = prep.prepare_view_page(&view, offset)?;
            let mut bytes = vec![0; 4096];
            fs::File::open(page.path)?.read_exact_at(&mut bytes, page.offset)?;
            assert_eq!(bytes, &reference[offset as usize..offset as usize + 4096]);
        }
    }
    Ok(())
}
