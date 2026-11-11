use anyhow::Result;
use incremental_dax::overlay_upper::{recover_seal, OverlayUpper, SealStop};
use overlaybd::{
    backend::local::LocalFile, index_file::LSMTReadOnlyFile, virtual_file::VirtualFile,
};
use std::{
    fs::{self, File},
    os::unix::fs::{FileExt, MetadataExt},
    sync::Arc,
};

#[test]
fn sparse_chunk_membership_survives_zero_discard_and_restart() -> Result<()> {
    use incremental_dax::overlay_upper::CHUNK_SIZE;
    let temp = tempfile::tempdir()?;
    tokio::runtime::Runtime::new()?.block_on(async {
        let path = temp.path().join("sparse");
        let mut upper = OverlayUpper::create(&path, "sparse", 1, 3 * CHUNK_SIZE, 8).await?;
        for page in [63, 0, 65] {
            upper.write_pages_coalesced(page * 4096, &[7; 4096]).await?;
        }
        let before = upper.delta();
        let initial = upper.layout_revision();
        let chunks = upper.layout_since(0)?;
        assert_eq!(chunks.len(), 2);
        assert_eq!(chunks[0].members, 1 | (1 << 63));
        assert_eq!(chunks[0].runs.len(), 2);
        assert_eq!(chunks[1].members, 2);
        let fence = upper.flush().await?;
        upper.discard_pages(0, 4096).await?;
        upper.write_pages_coalesced(63 * 4096, &[0; 4096]).await?;
        assert!(upper.layout_since(initial)?.is_empty());
        assert!(upper.seal(&fence, None).await.is_err());
        upper.discard_pages(64 * 4096, 2 * 4096).await?;
        let changes = upper.layout_since(initial)?;
        assert_eq!(changes.len(), 1);
        assert_eq!(changes[0].members, 3);
        assert_eq!(upper.layout_revision(), initial + 1);
        upper.flush().await?;
        let revision = upper.layout_revision();
        drop(upper);
        let mut upper = OverlayUpper::reopen(&path, 8).await?;
        assert_eq!(upper.layout_revision(), revision);
        assert!(upper.layout_since(revision)?.is_empty());
        for receipt in &before {
            let now = upper
                .delta()
                .into_iter()
                .find(|p| p.logical == receipt.logical)
                .unwrap();
            assert_eq!(now.offset, receipt.offset);
            assert_eq!(now.layout_revision, receipt.layout_revision);
        }
        upper.write_pages_coalesced(0, &[9; 4096]).await?;
        assert!(upper.layout_since(revision)?.is_empty());
        let fence = upper.flush().await?;
        let sealed = upper.seal(&fence, None).await?;
        assert_eq!(sealed.layout_revision, revision);
        let reader = LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(sealed.path)?)).await?;
        assert_eq!(reader.read_at(0, 4096).await?.as_ref(), &[9; 4096]);
        assert_eq!(
            reader.read_at(63 * 4096, 3 * 4096).await?.as_ref(),
            &[0; 3 * 4096]
        );
        // Unregistered members remain holes in the upper index.
        let mut mappings = Vec::new();
        reader
            .index()
            .lookup(overlaybd::index::Segment::new(8, 8), &mut mappings);
        assert!(mappings.is_empty());
        Ok(())
    })
}

#[test]
fn version_two_zero_mapping_migrates_once_to_a_stable_slot() -> Result<()> {
    use overlaybd::index_file::{create_file_rw, LayerInfo, RwLayout};
    let temp = tempfile::tempdir()?;
    tokio::runtime::Runtime::new()?.block_on(async {
        let path = temp.path().join("legacy");
        fs::create_dir(&path)?;
        let mut info = LayerInfo::new(Arc::new(LocalFile::new(path.join("upper.data"))?),
            Some(Arc::new(LocalFile::new(path.join("upper.index"))?)), 8192);
        info.rw_layout = RwLayout::HybridLogStructured;
        let file = create_file_rw(info).await?;
        file.discard_range(0, 4096).await?;
        file.sync().await?;
        drop(file);
        let meta = fs::metadata(path.join("upper.data"))?;
        let identity = serde_json::json!({"owner":"legacy", "epoch":1, "device":meta.dev(), "inode":meta.ino()});
        fs::write(path.join("state.json"), serde_json::to_vec(&serde_json::json!({
            "version":2, "identity":identity, "length":8192, "sequence":1, "seal_eof":null,
            "pages":{"0":{"identity":identity, "logical":0, "allocation_generation":1, "sequence":1, "offset":null}}
        }))?)?;
        let mut upper = OverlayUpper::reopen(&path, 8).await?;
        assert_eq!(upper.layout_since(0)?[0].runs[0].offset, None);
        upper.write_pages_coalesced(0, &[0; 4096]).await?;
        let receipt = upper.delta()[0].clone();
        assert!(receipt.offset.is_some());
        assert_eq!(receipt.allocation_generation, 2);
        for value in [7, 0, 9] {
            upper.write_pages_coalesced(0, &[value; 4096]).await?;
            assert!(upper.layout_since(receipt.layout_revision)?.is_empty());
        }
        upper.flush().await?;
        drop(upper);
        let mut upper = OverlayUpper::reopen(&path, 8).await?;
        assert_eq!(upper.layout_revision(), receipt.layout_revision);
        assert_eq!(upper.delta()[0].offset, receipt.offset);
        assert_eq!(upper.read(0, 4096).await?, vec![9; 4096]);
        let fence = upper.flush().await?;
        upper.seal(&fence, None).await?;
        Ok(())
    })
}

#[test]
fn full_pages_receipts_fences_and_same_inode_seal() -> Result<()> {
    let temp = tempfile::tempdir()?;
    tokio::runtime::Runtime::new()?.block_on(async {
        let mut upper =
            OverlayUpper::create(temp.path().join("upper"), "parent", 1, 32 * 4096, 2).await?;
        let id = upper.identity().clone();
        let a = upper.write_page(&id, 8192, &[1; 4096]).await?;
        assert_eq!(a.offset, Some(4096));
        let fence_a = upper.flush().await?;
        let b = upper.write_page(&id, 8192, &[2; 4096]).await?;
        assert_eq!(a.offset, b.offset);
        assert_eq!(a.allocation_generation, b.allocation_generation);
        assert!(b.sequence > a.sequence);
        assert!(upper.seal(&fence_a, None).await.is_err());
        let zero = upper.write_page(&id, 0, &[0; 4096]).await?;
        assert_eq!(zero.offset, Some(8192));
        assert!(upper.write_page(&id, 4096, &[3; 4096]).await.is_err());
        assert_eq!(upper.drain(1).len(), 1);
        let c = upper.write_page(&id, 4096, &[3; 4096]).await?;
        assert_eq!(c.offset, Some(12288));
        let fence = upper.flush().await?;
        let before = fs::read(upper.path())?;
        let sealed = upper.seal(&fence, None).await?;
        assert_eq!(sealed.body_copy_bytes, 0);
        assert_eq!(fs::metadata(&sealed.path)?.ino(), id.inode);
        assert_eq!(&fs::read(&sealed.path)?[..before.len()], &before);
        assert!(upper.write_page(&id, 0, &[7; 4096]).await.is_err());
        let reader = LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(&sealed.path)?)).await?;
        for (logical, value) in [(0, 0), (4096, 3), (8192, 2)] {
            assert_eq!(
                reader.read_at(logical, 4096).await?.as_ref(),
                &[value; 4096]
            );
        }
        let mut bytes = [0; 4096];
        File::open(&sealed.path)?.read_exact_at(&mut bytes, b.offset.unwrap())?;
        assert_eq!(bytes, [2; 4096]);
        Ok(())
    })
}

#[test]
fn repeated_flush_recovery_zero_stability_and_stale_owner() -> Result<()> {
    let temp = tempfile::tempdir()?;
    tokio::runtime::Runtime::new()?.block_on(async {
        let path = temp.path().join("upper");
        let mut upper = OverlayUpper::create(&path, "parent", 2, 8192, 8).await?;
        let id = upper.identity().clone();
        let a = upper.write_page(&id, 0, &[1; 4096]).await?;
        upper.flush().await?;
        let z = upper.write_page(&id, 0, &[0; 4096]).await?;
        let b = upper.write_page(&id, 0, &[2; 4096]).await?;
        assert_eq!(z.allocation_generation, a.allocation_generation);
        assert_eq!(b.allocation_generation, z.allocation_generation);
        assert_eq!(a.offset, b.offset);
        upper.flush().await?;
        assert!(OverlayUpper::reopen(&path, 8).await.is_err());
        drop(upper);
        let mut upper = OverlayUpper::reopen(&path, 8).await?;
        assert_eq!(upper.read(0, 4096).await?, vec![2; 4096]);
        assert_eq!(upper.delta()[0].offset, b.offset);
        assert!(upper.delta()[0].sequence > b.sequence);
        let mut stale = id.clone();
        stale.epoch += 1;
        assert!(upper.write_page(&stale, 0, &[9; 4096]).await.is_err());
        assert!(upper.write_page(&id, 512, &[3; 4096]).await.is_err());
        assert!(upper.write_page(&id, 0, &[3; 512]).await.is_err());
        assert!(upper.write_page(&id, 8192, &[3; 4096]).await.is_err());
        let fence = upper.flush().await?;
        upper.seal(&fence, None).await?;
        drop(upper);
        assert!(OverlayUpper::reopen(&path, 8).await.is_err());
        recover_seal(&path).await?;
        Ok(())
    })
}

#[test]
fn batched_pages_preserve_zero_slots_recovery_and_queue_atomicity() -> Result<()> {
    let temp = tempfile::tempdir()?;
    tokio::runtime::Runtime::new()?.block_on(async {
        let path = temp.path().join("batch");
        let mut upper = OverlayUpper::create(&path, "batch", 1, 16 * 4096, 8).await?;
        let identity = upper.identity().clone();
        let mut bytes = vec![1; 8 * 4096];
        bytes[2 * 4096..4 * 4096].fill(0);
        let first = upper.write_pages(&identity, 0, &bytes).await?;
        assert_eq!(first.len(), 8);
        assert!(first[2..4].iter().all(|p| p.offset.is_some()));
        assert_eq!(first[1].offset, first[0].offset.map(|o| o + 4096));
        // A request exceeding the delivery budget cannot partially write.
        let sequence = upper.sequence();
        assert!(upper
            .write_pages(&identity, 7 * 4096, &[9; 8192])
            .await
            .is_err());
        assert_eq!(upper.sequence(), sequence);
        assert_eq!(upper.read(7 * 4096, 4096).await?, vec![1; 4096]);
        upper.drain(8);
        bytes.fill(2);
        let second = upper.write_pages(&identity, 0, &bytes).await?;
        for n in [0, 1, 4, 5, 6, 7] {
            assert_eq!(first[n].offset, second[n].offset);
            assert_eq!(
                first[n].allocation_generation,
                second[n].allocation_generation
            );
        }
        for n in [2, 3] {
            assert!(second[n].offset.is_some());
            assert_eq!(
                second[n].allocation_generation,
                first[n].allocation_generation
            );
        }
        let fence = upper.flush().await?;
        let state_meta = fs::metadata(path.join("state.json"))?;
        assert_eq!(upper.flush().await?.sequence, fence.sequence);
        assert_eq!(
            fs::metadata(path.join("state.json"))?.ino(),
            state_meta.ino()
        );
        drop(upper);
        let mut upper = OverlayUpper::reopen(&path, 8).await?;
        assert_eq!(upper.read(0, bytes.len()).await?, bytes);
        assert!(upper.seal(&fence, None).await.is_err());
        let fence = upper.flush().await?;
        let sealed = upper.seal(&fence, None).await?;
        let reader = LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(&sealed.path)?)).await?;
        assert_eq!(reader.read_at(0, bytes.len()).await?.as_ref(), bytes);
        Ok(())
    })
}

#[test]
fn interrupted_seal_only_recovers_forward() -> Result<()> {
    let temp = tempfile::tempdir()?;
    tokio::runtime::Runtime::new()?.block_on(async {
        for (n, stop) in [SealStop::Intent, SealStop::Trailer]
            .into_iter()
            .enumerate()
        {
            let path = temp.path().join(format!("upper-{n}"));
            let mut upper = OverlayUpper::create(&path, "parent", 1, 8192, 8).await?;
            let id = upper.identity().clone();
            upper.write_page(&id, 4096, &[7; 4096]).await?;
            let fence = upper.flush().await?;
            assert!(upper.seal(&fence, Some(stop)).await.is_err());
            assert!(upper.write_page(&id, 0, &[8; 4096]).await.is_err());
            drop(upper);
            assert!(OverlayUpper::reopen(&path, 8).await.is_err());
            // Intent case also exercises an interrupted partial index append.
            if stop == SealStop::Intent {
                use std::io::Write;
                fs::OpenOptions::new()
                    .append(true)
                    .open(path.join("upper.data"))?
                    .write_all(&[0x55; 23])?;
            }
            let sealed = recover_seal(&path).await?;
            let reader =
                LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(&sealed.path)?)).await?;
            assert_eq!(reader.read_at(4096, 4096).await?.as_ref(), &[7; 4096]);
            assert_eq!(sealed.fence.identity, id);
            assert_eq!(
                recover_seal(&path).await?.index_trailer_bytes,
                sealed.index_trailer_bytes
            );
            // A version-2 terminal epoch reconstructs the same layout cursor
            // through both forward recovery and status-only reopening.
            let state_path = path.join("state.json");
            let mut state: serde_json::Value = serde_json::from_slice(&fs::read(&state_path)?)?;
            state["version"] = 2.into();
            // Build the historical object-shaped wire representation explicitly;
            // v4 stores compact tuples and one epoch identity.
            state["pages"] = serde_json::to_value(sealed.pages.iter()
                .map(|p| (p.logical, p)).collect::<std::collections::BTreeMap<_, _>>())?;
            state.as_object_mut().unwrap().remove("layout_revision");
            for receipt in state["pages"].as_object_mut().unwrap().values_mut() {
                receipt.as_object_mut().unwrap().remove("layout_revision");
            }
            fs::write(&state_path, serde_json::to_vec(&state)?)?;
            let migrated = recover_seal(&path).await?;
            let terminal = OverlayUpper::open_terminal(&path, 8)?;
            assert_eq!(terminal.layout_revision(), migrated.layout_revision);
            assert_eq!(terminal.layout_since(0)?.len(), 1);
        }
        Ok(())
    })
}

#[test]
fn import_reuses_ancestors_and_keys_partial_pages_by_parent() -> Result<()> {
    use incremental_dax::runtime_layers::{prepare_stack, Encoding, LayerInput};
    use overlaybd::{
        index_file::{open_files_ro, LSMTFile},
        zfile::{zfile_compress, CompressArgs, CompressOptions},
    };
    use std::os::unix::fs::PermissionsExt;
    let temp = tempfile::tempdir()?;
    tokio::runtime::Runtime::new()?.block_on(async {
        let mut bases = Vec::new();
        for byte in [1, 2] {
            let mut upper =
                OverlayUpper::create(temp.path().join(format!("base-{byte}")), "base", 1, 8192, 8)
                    .await?;
            let id = upper.identity().clone();
            for logical in [0, 4096] {
                upper.write_page(&id, logical, &[byte; 4096]).await?;
            }
            let fence = upper.flush().await?;
            bases.push(upper.seal(&fence, None).await?.path);
        }
        let fragment = temp.path().join("fragment");
        let zipped = temp.path().join("fragment.zfile");
        let upper = LSMTFile::create(
            Arc::new(LocalFile::new(&fragment)?),
            Some(Arc::new(LocalFile::new(
                temp.path().join("fragment.index"),
            )?)),
            8192,
            false,
        )
        .await?;
        upper.write_at(512, &[7; 512]).await?;
        upper.close_seal().await?;
        upper.sync().await?;
        drop(upper);
        let dst = Arc::new(LocalFile::new(&zipped)?);
        zfile_compress(
            Arc::new(LocalFile::open_ro(&fragment)?),
            dst.clone(),
            &CompressArgs::new(CompressOptions::new(CompressOptions::LZ4, 4096, 0)),
        )
        .await?;
        dst.sync().await?;
        drop(dst);
        for path in [&fragment, &zipped] {
            fs::set_permissions(path, fs::Permissions::from_mode(0o444))?;
        }
        let mut outputs = Vec::new();
        for (n, base) in bases.iter().enumerate() {
            for (path, encoding) in [(&fragment, Encoding::Raw), (&zipped, Encoding::Zfile)] {
                let inputs = [
                    LayerInput {
                        path: base.clone(),
                        encoding: Encoding::Raw,
                    },
                    LayerInput {
                        path: path.clone(),
                        encoding,
                    },
                ];
                let prepared = prepare_stack(temp.path().join("cache"), &inputs).await?;
                assert_eq!(prepared[0].path, *base);
                assert!(prepared[0].reused);
                assert_eq!(prepared[1].converted_pages, 1);
                let files: Vec<Arc<dyn VirtualFile>> = prepared
                    .iter()
                    .map(|p| Ok(Arc::new(LocalFile::open_ro(&p.path)?) as Arc<dyn VirtualFile>))
                    .collect::<Result<_>>()?;
                let reader = open_files_ro(&files).await?;
                let mut expected = vec![(n + 1) as u8; 8192];
                expected[512..1024].fill(7);
                assert_eq!(reader.read_at(0, 8192).await?.as_ref(), expected);
                fs::hard_link(
                    &prepared[1].path,
                    temp.path().join(format!("lease-{}", outputs.len())),
                )?;
                let again = prepare_stack(temp.path().join("cache"), &inputs).await?;
                assert!(again.iter().all(|p| p.reused && p.converted_pages == 0));
                assert_eq!(again[1].path, prepared[1].path);
                outputs.push(prepared[1].path.clone());
            }
        }
        assert_eq!(
            outputs
                .iter()
                .collect::<std::collections::BTreeSet<_>>()
                .len(),
            4
        );
        Ok(())
    })
}

#[test]
fn upper_only_seal_preserves_virtual_size_clipping() -> Result<()> {
    use overlaybd::{index::Segment, index_file::LSMTFile};
    let temp = tempfile::tempdir()?;
    tokio::runtime::Runtime::new()?.block_on(async {
        let path = temp.path().join("upper");
        let upper = LSMTFile::create(
            Arc::new(LocalFile::new(&path)?),
            Some(Arc::new(LocalFile::new(temp.path().join("index"))?)),
            12288,
            false,
        )
        .await?;
        upper.write_at(0, &[8; 12288]).await?;
        upper.truncate(4608).await?;
        upper.close_seal().await?;
        upper.sync().await?;
        drop(upper);
        let reader = LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(&path)?)).await?;
        let mut mappings = Vec::new();
        reader.index().lookup(Segment::new(0, 24), &mut mappings);
        assert!(mappings.iter().all(|m| m.end() <= 9));
        assert_eq!(reader.read_at(0, 12288).await?.as_ref(), &[8; 4608]);
        Ok(())
    })
}
