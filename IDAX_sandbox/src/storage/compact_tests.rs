//! Logical-byte, old-root, fault-atomicity and long-chain integration checks.
use anyhow::Result;
use overlaybd::{
    config::UpperMode,
    helper::prepare_runtime_upper,
    image_file::ImageFile,
    image_service::ImageService,
    index::SegmentMapping,
    index_file::LSMTReadOnlyFile,
    shared_index::{CompactPlan, CompactPolicy, SharedIndex, Source},
    virtual_file::VirtualFile,
};
use serde_json::json;
use std::{collections::BTreeSet, fs, os::unix::fs::MetadataExt, path::Path, sync::Arc};

async fn image(directory: &Path, size: usize, root: Option<&Path>) -> Result<ImageFile> {
    fs::create_dir_all(directory)?;
    let data = directory.join("upper.data");
    let index = directory.join("upper.index");
    prepare_runtime_upper(
        &data,
        Some(&index),
        size as u64,
        UpperMode::HybridLogStructured,
    )?;
    fs::write(
        directory.join("global.json"),
        serde_json::to_vec(&json!({"ioEngine":2,
        "enableAudit":false,"cacheConfig":{"cacheType":"file","cacheDir":directory.join("cache"),"cacheSizeGB":1},
        "download":{"enable":false}}))?,
    )?;
    fs::write(
        directory.join("image.json"),
        serde_json::to_vec(&json!({"lowers":[],"nativeIndex":root,
        "upper":{"mode":"hybridLogStructured","data":data,"index":index}}))?,
    )?;
    let service = ImageService::from_config_path(directory.join("global.json")).await?;
    service
        .create_image_file(directory.join("image.json"))
        .await
}
async fn body(
    directory: &Path,
    size: usize,
    writes: &[(usize, Vec<u8>)],
) -> Result<(Source, Vec<SegmentMapping>)> {
    let image = image(directory, size, None).await?;
    for (offset, bytes) in writes {
        assert_eq!(image.write_at(*offset as u64, bytes).await?, bytes.len());
    }
    let sealed = image.native_snapshot(&directory.join("image.json")).await?;
    let source = Source::body(Path::new(&sealed.sealed_data))?;
    let local = overlaybd::backend::local::LocalFile::builder()
        .write(false)
        .create(false)
        .direct_io(true)
        .open(&source.path)?;
    let layer = LSMTReadOnlyFile::open(Arc::new(local)).await?;
    Ok((source, layer.index_view().unwrap().mappings().to_vec()))
}
async fn compare(index: &SharedIndex, expected: &[u8]) -> Result<()> {
    index.audit()?;
    let file = LSMTReadOnlyFile::open_shared(&index.path, true)?;
    assert_eq!(file.read_at(0, expected.len()).await?.as_ref(), expected);
    Ok(())
}
fn runtime() -> tokio::runtime::Runtime {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
        .unwrap()
}

#[test]
fn static_upper_flush_copy_restore_preserves_private_runtime_writes() -> Result<()> {
    runtime().block_on(async {
        use crate::broker::static_upper::{copy_upper, restore_upper};
        let temp = tempfile::tempdir()?;
        let size = 2 << 20;
        let (base, mappings) = body(&temp.path().join("base"), size, &[(0, vec![7; 4096])]).await?;
        let root = SharedIndex::build(&temp.path().join("root.json"), size as u64, vec![Some(base)], &mappings)?;
        let parent_dir = temp.path().join("parent");
        let parent = image(&parent_dir, size, Some(&root.path)).await?;
        parent.write_at(4096, &vec![42; 4096]).await?;
        parent.sync().await?;
        let config: serde_json::Value = serde_json::from_slice(&fs::read(parent_dir.join("image.json"))?)?;
        let snapshot = temp.path().join("snapshot"); fs::create_dir(&snapshot)?;
        let saved = copy_upper(&config["upper"], &snapshot)?;
        parent.write_at(4096, &vec![99; 4096]).await?;
        parent.sync().await?;
        let child_dir = temp.path().join("child");
        drop(image(&child_dir, size, Some(&root.path)).await?);
        restore_upper(&saved, &child_dir)?;
        let service = ImageService::from_config_path(child_dir.join("global.json")).await?;
        let child = service.create_image_file(child_dir.join("image.json")).await?;
        assert_eq!(child.read_at(0,4096).await?.as_ref(), &vec![7;4096]);
        assert_eq!(child.read_at(4096,4096).await?.as_ref(), &vec![42;4096]);
        child.write_at(8192, &vec![55;4096]).await?;
        child.sync().await?;
        assert_eq!(parent.read_at(4096,4096).await?.as_ref(), &vec![99;4096]);
        assert_eq!(parent.read_at(8192,4096).await?.as_ref(), &vec![0;4096]);
        let after: serde_json::Value = serde_json::from_slice(&fs::read(&root.path)?)?;
        assert_eq!(after["sources"].as_array().unwrap().iter().filter(|v| !v.is_null()).count(), 1);
        Ok(())
    })
}

#[test]
fn compact_empty_disk_recycles_zero_and_reads_legacy_roots() -> Result<()> {
    runtime().block_on(async {
        let temp = tempfile::tempdir()?;
        let size = 2 << 20;
        let mut expected = vec![0u8; size];
        let mut root =
            SharedIndex::build(&temp.path().join("empty.json"), size as u64, vec![], &[])?;
        assert!(!root.root.protected_prefix);
        let mut legacy = serde_json::to_value(&root.root)?;
        legacy.as_object_mut().unwrap().remove("protected_prefix");
        let legacy: overlaybd::shared_index::Root = serde_json::from_value(legacy)?;
        assert!(legacy.protected_prefix);
        let policy = CompactPolicy {
            mode: "auto".into(),
            selective: true,
            max_sources: 4,
            max_nodes: 4,
            min_liveness: 0.0,
            min_reclaim_bytes: u64::MAX,
        };
        let mut compacted_zero = false;
        let mut count = 0;
        for generation in 1..=40 {
            let offset = generation * 4096;
            let bytes = vec![generation as u8; 4096];
            let (source, mut changes) = body(
                &temp.path().join(format!("body-{generation}")),
                size,
                &[(offset, bytes.clone())],
            )
            .await?;
            expected[offset..offset + 4096].copy_from_slice(&bytes);
            let id = root.root.free_source()?;
            for mapping in &mut changes {
                mapping.tag = id as u8;
            }
            root = root.updated(
                &temp.path().join(format!("root-{generation}.json")),
                Some((id, source)),
                &changes,
            )?;
            if let Some(plan) = policy.select(&root.root)? {
                compacted_zero |= plan.selected.contains(&0);
                let mut compact = root
                    .compact_suffix(
                        &temp.path().join(format!("compact-{generation}.json")),
                        plan,
                        |_| Ok(()),
                    )
                    .await?;
                compact.persist();
                root = compact.index.clone();
                count += 1;
            }
            assert!(!root.root.protected_prefix);
            assert!(root.root.sources.iter().flatten().count() < 4);
            compare(&root, &expected).await?;
        }
        assert!(count >= 10 && compacted_zero);
        Ok(())
    })
}

#[test]
fn compact_node_budget_preserves_all_body_inodes() -> Result<()> {
    runtime().block_on(async {
        let temp = tempfile::tempdir()?;
        let size = 64usize << 30;
        let (source, mappings) =
            body(&temp.path().join("base"), size, &[(0, vec![41; 4096])]).await?;
        let mut root = SharedIndex::build(
            &temp.path().join("root-0.json"),
            size as u64,
            vec![Some(source)],
            &mappings,
        )?;
        let policy = CompactPolicy {
            mode: "auto".into(),
            selective: true,
            max_sources: 128,
            max_nodes: 4,
            min_liveness: 0.0,
            min_reclaim_bytes: u64::MAX,
        };
        let mut count = 0;
        for generation in 1..=40 {
            let (source, mut changes) = body(
                &temp.path().join(format!("body-{generation}")),
                size,
                &[(0, vec![generation as u8; 4096])],
            )
            .await?;
            let id = root.root.free_source()?;
            for mapping in &mut changes {
                mapping.tag = id as u8;
                mapping.segment.offset += generation * 131072;
            }
            root = root.updated(
                &temp.path().join(format!("root-{generation}.json")),
                Some((id, source)),
                &changes,
            )?;
            let before = root.root.sources.clone();
            if let Some(plan) = policy.select(&root.root)? {
                assert!(plan.selected.is_empty() && plan.repack_nodes);
                let mut compact = root
                    .compact_suffix(
                        &temp.path().join(format!("nodes-{generation}.json")),
                        plan,
                        |_| Ok(()),
                    )
                    .await?;
                compact.index.audit()?;
                assert_eq!(compact.index.root.sources, before);
                assert_eq!(compact.stats.copied_bytes, 0);
                compact.persist();
                root = compact.index.clone();
                count += 1;
            }
            assert!(root.root.nodes.iter().flatten().count() < 4);
            let file = LSMTReadOnlyFile::open_shared(&root.path, true)?;
            for n in 1..=generation {
                assert_eq!(
                    file.read_at(n * 64 * 1024 * 1024, 4096).await?.as_ref(),
                    vec![n as u8; 4096]
                );
            }
        }
        assert!(count >= 10);
        Ok(())
    })
}

#[test]
fn compact_ten_patterns_keep_bytes_prefix_and_old_roots() -> Result<()> {
    runtime().block_on(async {
        let temp = tempfile::tempdir()?;
        let size = 256 << 10;
        for pattern in 0..10 {
            let work = temp.path().join(format!("pattern-{pattern}"));
            fs::create_dir(&work)?;
            let mut expected = vec![0x31; size];
            let (base, mappings) = body(&work.join("base"), size, &[(0, expected.clone())]).await?;
            let st = fs::metadata(&base.path)?;
            let base_identity = (st.dev(), st.ino());
            let mut root = SharedIndex::build(
                &work.join("root-0.json"),
                size as u64,
                vec![Some(base.clone())],
                &mappings,
            )?;
            let retained = root.clone();
            let mut seed = 17 + pattern as u64;
            for generation in 1..=12 {
                seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
                let sectors = size / 512;
                let (start, len) = match pattern {
                    0 => (0, 32),
                    1 => (sectors - 19, 19),
                    2 => (generation * 7, 1),
                    3 => ((generation % 2) * 128, 128),
                    4 => (generation * 17, 17),
                    5 => ((seed as usize % 60) * 8, 8),
                    6 => (1, 255),
                    7 => (sectors / 2 - 3, 7),
                    8 => ((generation % 3) * 64 + 1, 63),
                    _ => ((seed as usize % (sectors - 25)), 25),
                };
                let bytes = vec![
                    if (generation + pattern) % 4 == 0 {
                        0
                    } else {
                        (generation + pattern + 1) as u8
                    };
                    len * 512
                ];
                expected[start * 512..(start + len) * 512].copy_from_slice(&bytes);
                let (source, mut changes) = body(
                    &work.join(format!("body-{generation}")),
                    size,
                    &[(start * 512, bytes)],
                )
                .await?;
                let id = root.root.free_source()?;
                for mapping in &mut changes {
                    mapping.tag = id as u8;
                }
                root = root.updated(
                    &work.join(format!("root-{generation}.json")),
                    Some((id, source)),
                    &changes,
                )?;
                let plan = CompactPlan {
                    selected: root
                        .root
                        .sources
                        .iter()
                        .enumerate()
                        .skip(1)
                        .filter_map(|(n, v)| v.as_ref().map(|_| n))
                        .collect(),
                    repack_nodes: generation % 2 == 0,
                    reason: "test".into(),
                };
                let mut compact = root
                    .compact_suffix(
                        &work.join(format!("compact-{generation}.json")),
                        plan,
                        |_| Ok(()),
                    )
                    .await?;
                compare(&compact.index, &expected).await?;
                compare(&root, &expected).await?;
                compare(&retained, &vec![0x31; size]).await?;
                let st = fs::metadata(&base.path)?;
                assert_eq!((st.dev(), st.ino()), base_identity);
                assert!(compact.index.root.sources.iter().flatten().count() <= 2);
                compact.persist();
                root = compact.index.clone();
            }
        }
        Ok(())
    })
}

#[test]
fn retired_source_alias_survives_zero_and_slot_reuse() -> Result<()> {
    runtime().block_on(async {
        let temp = tempfile::tempdir()?;
        let dir = temp.path();
        let size = 16 << 10;
        let (base, map) = body(&dir.join("base"), size, &[(0, vec![1; size])]).await?;
        let base = SharedIndex::build(&dir.join("base.json"), size as u64, vec![Some(base)], &map)?;
        let (mut source, mut changes) =
            body(&dir.join("old"), size, &[(4096, vec![2; 4096])]).await?;
        let original = source.path.clone();
        let alias = dir.join("published.data");
        fs::hard_link(&original, &alias)?;
        source.path = alias.clone();
        let slot = base.root.free_source()?;
        for m in &mut changes {
            m.tag = slot as u8;
        }
        let parent = base.updated(&dir.join("parent.json"), Some((slot, source)), &changes)?;
        let held = LSMTReadOnlyFile::open_shared(&parent.path, true)?;
        let zero = parent.updated(
            &dir.join("zero.json"),
            None,
            &[SegmentMapping::new(8, 8, 0, true, 0)],
        )?;
        assert_eq!(zero.root.free_source()?, slot);
        let (new, mut writes) = body(&dir.join("new"), size, &[(4096, vec![3; 4096])]).await?;
        for m in &mut writes {
            m.tag = slot as u8;
        }
        let child = zero.updated(&dir.join("child.json"), Some((slot, new)), &writes)?;
        fs::rename(original, dir.join("retired.data"))?;
        let mut expected = vec![1; size];
        expected[4096..8192].fill(2);
        compare(&parent, &expected).await?;
        // Dropping an old publication must never clear a reused slot by number.
        fs::remove_file(alias)?;
        assert_eq!(held.read_at(0, size).await?.as_ref(), expected);
        drop(held);
        drop(parent);
        expected[4096..8192].fill(0);
        compare(&zero, &expected).await?;
        expected[4096..8192].fill(3);
        compare(&child, &expected).await?;
        Ok(())
    })
}

#[test]
fn compact_failure_preserves_root_and_removes_every_new_file() -> Result<()> {
    runtime().block_on(async {
        let temp = tempfile::tempdir()?;
        let size = 64 << 10;
        let (base, changes) =
            body(&temp.path().join("base"), size, &[(0, vec![0x31; size])]).await?;
        let original = SharedIndex::build(
            &temp.path().join("base.json"),
            size as u64,
            vec![Some(base)],
            &changes,
        )?;
        let (source, mut changes) = body(
            &temp.path().join("suffix"),
            size,
            &[(4096, vec![0x72; 8192])],
        )
        .await?;
        let id = original.root.free_source()?;
        for mapping in &mut changes {
            mapping.tag = id as u8;
        }
        let root =
            original.updated(&temp.path().join("root.json"), Some((id, source)), &changes)?;
        let mut expected = vec![0x31; size];
        expected[4096..12288].fill(0x72);
        let names = || -> Result<BTreeSet<_>> {
            Ok(fs::read_dir(temp.path())?
                .map(|e| e.map(|e| e.file_name()))
                .collect::<std::io::Result<_>>()?)
        };
        let before = names()?;
        for fault in ["compact-files-written", "compact-before-publish"] {
            let plan = CompactPlan {
                selected: BTreeSet::from([id]),
                repack_nodes: true,
                reason: "fault".into(),
            };
            let result = root
                .compact_suffix(&temp.path().join("failed.json"), plan, |point| {
                    anyhow::ensure!(point != fault, "injected {point}");
                    Ok(())
                })
                .await;
            assert!(result.is_err());
            assert_eq!(names()?, before);
            compare(&root, &expected).await?;
        }
        Ok(())
    })
}

#[test]
fn compact_native_300_generations_and_bounded_gc() -> Result<()> {
    runtime().block_on(async {
        let temp=tempfile::tempdir()?;let size=2<<20;
        let mut expected=vec![0x31;size];
        let (base,mappings)=body(&temp.path().join("base"),size,&[(0,expected.clone())]).await?;
        let base_st=fs::metadata(&base.path)?;
        let base=SharedIndex::build(&temp.path().join("base.json"),size as u64,vec![Some(base)],&mappings)?;
        let work=temp.path().join("runtime");let directory=work.join("native");
        let image=image(&directory,size,Some(&base.path)).await?;
        let mut gc=crate::native_gc_tests::TestCollector::new(&work)?;
        let mut rows=Vec::new();let mut compactions=0;
        for generation in 1..=300usize {
            // Keep distinct small residuals while repeatedly replacing hot
            // extents. Both body and radix-node slots would grow without GC+compact.
            for (start,len) in [(64<<10,16<<10),((128<<10)+(generation%2)*(16<<10),16<<10),
                ((256<<10)+generation*512,512)] {
                let bytes=vec![if generation%11==0 {0} else {(generation%251+1) as u8};len];
                assert_eq!(image.write_at(start as u64,&bytes).await?,len);
                expected[start..start+len].copy_from_slice(&bytes);
            }
            let snapshot=image.native_snapshot(&directory.join("image.json")).await?;
            if snapshot.compaction.is_some() {compactions+=1;}
            let (root,_)=image.native_index_state().await?;
            compare(&root,&expected).await?;
            let sources=root.root.sources.iter().flatten().count();let nodes=root.root.nodes.iter().flatten().count();
            assert!(sources<32 && nodes<32,"generation {generation}: {sources}/{nodes}");
            let st=fs::metadata(&root.root.sources[0].as_ref().unwrap().path)?;
            assert_eq!((st.dev(),st.ino()),(base_st.dev(),base_st.ino()));
            let mut removed=0;
            for _ in 0..8 {
                let step=gc.collect(64);assert!(step["examined"].as_u64().unwrap()<=64);
                assert!(step["errors"].as_array().unwrap().is_empty(),"{step}");
                removed+=step["removed_bytes"].as_u64().unwrap();
            }
            let disk:u64=fs::read_dir(&directory)?.filter_map(|e|e.ok()).filter_map(|e|e.metadata().ok()).filter(|m|m.is_file()).map(|m|m.blocks()*512).sum();
            assert!(disk<8<<20,"unbounded native disk at generation {generation}: {disk}");
            rows.push(json!({"generation":generation,"sources":sources,"nodes":nodes,"disk_bytes":disk,
                "gc_removed_bytes":removed,"compaction":snapshot.compaction}));
        }
        assert!(compactions>=10);
        let policy=CompactPolicy::from_env()?;
        let report=json!({"passed":true,"generations":300,"compactions":compactions,
            "source_budget":policy.max_sources,"node_budget":policy.max_nodes,"direct_io":true,"rows":rows});
        if let Some(path)=std::env::var_os("IDAX_COMPACT_TEST_REPORT") {fs::write(path,serde_json::to_vec_pretty(&report)?)?;}
        Ok(())
    })
}

#[path = "relocation_tests.rs"]
mod relocation_tests;
