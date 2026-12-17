//! POSIX publication checks. Loaded by test-ram-publish.sh in a disposable
//! AgentENV tree so test-only fixtures do not enter the attested server.
use super::Stream;
use crate::digest::FileDigest;
use crate::sandbox::FirecrackerSnapshotManifest;
use crate::snapshot::mock::write_mock_built_artifacts;
use crate::snapshot::repository::backends::posixfs::{
    PosixFsArtifactStore, PosixFsCatalogStore, PosixFsSnapshotRepository,
};
use crate::snapshot::repository::SnapshotRepository;
use crate::snapshot::{SnapshotId, SnapshotPublishMetadata, SNAPSHOT_ARTIFACT_LAYOUT};
use anyhow::Result;
use overlaybd::backend::local::LocalFile;
use overlaybd::index::SegmentMapping;
use overlaybd::index_file::{compact_ram_to, CommitArgs};
use overlaybd::virtual_file::VirtualFile;
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;

fn repository(root: &Path) -> PosixFsSnapshotRepository {
    PosixFsSnapshotRepository::new(
        Arc::new(PosixFsCatalogStore::new(root.to_owned())),
        Arc::new(PosixFsArtifactStore::new(root.to_owned())),
    )
}

async fn capture(local: &Path, fill: u8) -> Result<(PathBuf, FirecrackerSnapshotManifest)> {
    let (_, memory, mut manifest) = write_mock_built_artifacts(local)?;
    let input = Arc::new(LocalFile::new(local.join("ram"))?);
    let data = vec![fill; 1024 * 1024];
    input.write_at(0, &data).await?;
    let tmp = memory.with_extension("tmp");
    let mut args = CommitArgs::new(Arc::new(LocalFile::new(&tmp)?));
    args.concurrency = 32;
    let stream = Stream::start(&mut args, &tmp).unwrap();
    let mappings = [
        SegmentMapping::new(0, 1024, 0, false, 0),
        SegmentMapping::new(1024, 8, 0, true, 0),
        SegmentMapping::new(1040, 1008, 1040, false, 0),
    ];
    compact_ram_to(&[input], &mappings, data.len() as u64, args, false).await?;
    fs::rename(&tmp, &memory)?;
    manifest.ram_receipt = Some(stream.finish().await.unwrap());
    manifest.memory.virtual_size = data.len() as u64;
    fs::write(
        &manifest.memory.image_config_path,
        json!({"lowers":[{"file":memory}]}).to_string(),
    )?;
    fs::write(
        local.join("capture-timing.json"),
        json!({"save_ns":7,"path":"local","idax":{"source":5}}).to_string(),
    )?;
    fs::write(
        local.join("ram-timing.json"),
        json!({"ram_dirty_bytes":1044480,"ram_discarded_bytes":4096,"ram_zeroed_bytes":4096})
            .to_string(),
    )?;
    Ok((memory, manifest))
}

async fn publish(
    root: &Path,
    id: SnapshotId,
    source: &Path,
    manifest: FirecrackerSnapshotManifest,
    reused: bool,
) -> Result<()> {
    let expected = FileDigest::describe_blocking(source)?;
    let dir = root.join("snapshots").join(id.to_string());
    let metadata = SnapshotPublishMetadata {
        id,
        alias: None,
        ..SnapshotPublishMetadata::mock()
    };
    let ready = repository(root).publish(metadata, manifest).await?;
    let layers = ready.committed.unwrap().memory_layers;
    assert_eq!(layers.len(), 1);
    assert_eq!(layers[0].digest, expected.sha256);
    assert_eq!(layers[0].size, expected.size);
    let stored = PosixFsArtifactStore::new(root.to_owned()).managed_layer_path(&layers[0].digest);
    assert_eq!(FileDigest::describe_blocking(&stored)?, expected);
    let published = fs::read_to_string(dir.join(SNAPSHOT_ARTIFACT_LAYOUT.firecracker_manifest))?;
    assert!(!published.contains("ramReceipt"));
    assert!(!published.contains(&expected.sha256));
    let t: Value = serde_json::from_slice(&fs::read(dir.join("capture-timing.json"))?)?;
    assert_eq!(t["save_ns"], 7);
    assert!(t.get("idax").is_none());
    assert!(t.get("path").is_none());
    assert_eq!(t["ram_zeroed_bytes"], 4096);
    assert_eq!(t["ram_discarded_bytes"], 4096);
    assert_eq!(t["ram_dirty_bytes"], 1044480);
    assert_eq!(
        t["ram_reused_bytes"],
        if reused { expected.size } else { 0 }
    );
    assert_eq!(
        t["ram_rehash_bytes"],
        if reused { 0 } else { expected.size }
    );
    Ok(())
}

#[tokio::test]
async fn parallel_siblings_use_their_own_digests() -> Result<()> {
    let temp = tempfile::tempdir()?;
    let root = temp.path();
    let run = |name: &str, fill| {
        let local = root.join(name);
        async move {
            let (file, manifest) = capture(&local, fill).await?;
            publish(root, SnapshotId::generate(), &file, manifest, true).await
        }
    };
    tokio::try_join!(run("a", 19), run("b", 97), run("c", 19))?;
    Ok(())
}

#[tokio::test]
async fn replaced_file_with_equal_length_falls_back_to_full_hash() -> Result<()> {
    let temp = tempfile::tempdir()?;
    let root = temp.path();
    let (file, manifest) = capture(&root.join("a"), 19).await?;
    let (other, _) = capture(&root.join("b"), 97).await?;
    assert_eq!(fs::metadata(&file)?.len(), fs::metadata(&other)?.len());
    fs::rename(&other, &file)?;
    publish(root, SnapshotId::generate(), &file, manifest, false).await
}

#[tokio::test]
async fn interrupted_before_commit_stays_hidden_and_can_be_republished() -> Result<()> {
    const PHASE: &str = "IDAX_TEST_RAM_PUBLISH_UNCOMMITTED";
    if let Ok(id) = std::env::var(PHASE) {
        // The subprocess exits after fsync and before the catalog marker,
        // without running any destructors or abort_publish cleanup.
        let id = SnapshotId::parse(&id)?;
        let root = std::env::current_dir()?;
        let (_, manifest) = capture(&root.join("a"), 19).await?;
        let _session = PosixFsCatalogStore::new(root.clone()).begin_publish(&id)?;
        PosixFsArtifactStore::new(root).import_built_artifacts(&id, &manifest)?;
        std::process::exit(73);
    }
    let temp = tempfile::tempdir()?;
    let root = temp.path();
    let id = SnapshotId::generate();
    let status = std::process::Command::new(std::env::current_exe()?)
        .arg("ram_publish::repository_tests::interrupted_before_commit_stays_hidden_and_can_be_republished")
        .current_dir(root)
        .env(PHASE, id.to_string())
        .status()?;
    assert_eq!(status.code(), Some(73));
    assert!(repository(root).get(&id.to_string()).await?.is_none());
    let local = root.join("a");
    let manifest = FirecrackerSnapshotManifest::new(
        local.join(SNAPSHOT_ARTIFACT_LAYOUT.vm_state),
        local.join(SNAPSHOT_ARTIFACT_LAYOUT.memory_image_config),
        1024 * 1024,
        local.join(SNAPSHOT_ARTIFACT_LAYOUT.rootfs_image_config),
        32768,
        &[],
    )?;
    assert!(manifest.ram_receipt.is_none());
    publish(
        root,
        id,
        &local.join("mem.overlaybd.commit"),
        manifest,
        false,
    )
    .await
}

#[tokio::test]
async fn failed_import_rolls_back_then_retries_without_stale_hash() -> Result<()> {
    let temp = tempfile::tempdir()?;
    let root = temp.path();
    let (file, manifest) = capture(&root.join("a"), 19).await?;
    let id = SnapshotId::generate();
    let metadata = SnapshotPublishMetadata {
        id: id.clone(),
        alias: None,
        ..SnapshotPublishMetadata::mock()
    };
    let mut broken = manifest.clone();
    broken.rootfs.image_config_path = root.join("missing.json");
    assert!(repository(root).publish(metadata, broken).await.is_err());
    assert!(repository(root).get(&id.to_string()).await?.is_none());
    assert!(!root.join("snapshots").join(id.to_string()).exists());
    publish(root, id, &file, manifest, false).await
}
