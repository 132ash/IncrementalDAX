//! Standalone transport and Hybrid tests. No guest claim is made here.
use super::*;
use overlaybd::shared_index::SharedIndex;
use std::os::unix::fs::{FileExt, MetadataExt};

const SIZE: u64 = 4 << 20;
const BLOCK: u64 = 19 * PAGE;

async fn branch(dir: &Path, root: &Path) -> Result<Arc<Target>> {
    initialize_mode_engine(
        dir,
        SIZE,
        &["--block-root".into(), root.to_string_lossy().into_owned()],
        UpperMode::HybridLogStructured,
        2,
    )?;
    Ok(Arc::new(Target::writable(open(dir).await?, false).await?))
}

async fn fixture(dir: &Path) -> Result<(Arc<Target>, Value)> {
    let root = dir.join("base.json");
    SharedIndex::build(&root, SIZE, vec![], &[])?;
    let target = branch(dir, &root).await?;
    // Force a sector-aligned but page-unaligned current append position.
    target.image.write_at(0, &[0x5a; 512]).await?;
    let info = reserve(target.clone(), dir).await?.value;
    assert!(reserve(target.clone(), dir).await.is_err());
    assert!(pre_seal(&target).is_err());
    assert!(open(dir).await.is_err());
    let offset = info["offset"].as_u64().unwrap();
    assert_eq!(offset % PAGE, 0);
    let path = info["path"].as_str().unwrap();
    let file = fs::File::options().write(true).read(true).open(path)?;
    let st = file.metadata()?;
    assert_eq!(info["inode"], st.ino());
    assert_eq!(info["device"], st.dev());
    let ptr = unsafe {
        libc::mmap(
            std::ptr::null_mut(),
            4096,
            libc::PROT_READ | libc::PROT_WRITE,
            libc::MAP_SHARED,
            file.as_raw_fd(),
            offset as i64,
        )
    };
    ensure!(ptr != libc::MAP_FAILED, "slot mmap failed");
    // The mapping belongs to this test exclusively and is never used again.
    unsafe {
        ptr.cast::<u8>().write_bytes(0x3c, 4096);
        assert_eq!(libc::munmap(ptr, 4096), 0);
    }
    drop(file);
    target.image.write_at(BLOCK + PAGE, &[0x7a; 4096]).await?;
    assert_eq!(
        target.image.read_at(BLOCK, 4096).await?.as_ref(),
        &[0; 4096]
    );
    Ok((target, info))
}

async fn request(dir: &Path, token: u64, block: u64, op: u64) -> Result<u64> {
    let mut stream = UnixStream::connect(dir.join("late.sock")).await?;
    for n in [token, block, op] {
        stream.write_all(&n.to_le_bytes()).await?;
    }
    let result = stream.read_u64_le().await?;
    assert!(UnixStream::connect(dir.join("late.sock")).await.is_err());
    Ok(result)
}

async fn checkpoint(target: &Target, dir: &Path) -> Result<PathBuf> {
    let _guard = target.barrier.write().await;
    target.check_upper()?;
    pre_seal(target)?;
    let cut = target
        .image
        .native_snapshot(&dir.join("image.json"))
        .await?;
    sealed(target, dir);
    assert_eq!(cut.payload_copy_bytes, 0);
    let (index, changes) = target.image.native_index_state().await?;
    index.audit()?;
    assert!(changes.is_empty());
    Ok(index.path.clone())
}

#[tokio::test]
async fn bind_in_place_reopen_and_fork() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let dir = tmp.path();
    let (target, info) = fixture(dir).await?;
    let token = info["token"].as_u64().unwrap();
    assert_eq!(request(dir, token, BLOCK, 1).await?, 1);
    assert_eq!(
        target.image.read_at(BLOCK, 4096).await?.as_ref(),
        &[0x3c; 4096]
    );
    let root = checkpoint(&target, dir).await?;
    let report = target.stats.late.status(None)?;
    assert_eq!(report["state"], "bound");
    assert_eq!(report["sealed"], true);
    assert_eq!(report["index_bytes"], 16);
    assert_eq!(report["payload_bytes"], 0);
    assert_eq!(report["ordinary_bytes"], 0);
    drop(target);
    let a = branch(&dir.join("a"), &root).await?;
    let b = branch(&dir.join("b"), &root).await?;
    for sibling in [&a, &b] {
        let reply =
            sources::resolve(&sibling.image, &json!({"offset":BLOCK, "length":PAGE})).await?;
        assert_eq!(reply.value["runs"][0]["kind"], "immutable");
        assert_eq!(reply.value["runs"][0]["file_offset"], info["offset"]);
        let st = reply.files[0].metadata()?;
        assert_eq!(st.ino(), info["inode"]);
        assert_eq!(st.dev(), info["device"]);
        assert_eq!(st.mode() & 0o222, 0);
        assert_eq!(
            sibling.image.read_at(BLOCK, 4096).await?.as_ref(),
            &[0x3c; 4096]
        );
    }
    a.image.write_at(BLOCK + 512, &[0x55; 512]).await?;
    checkpoint(&a, &dir.join("a")).await?;
    let mut changed = [0x3c; 4096];
    changed[512..1024].fill(0x55);
    assert_eq!(
        open(&dir.join("a"))
            .await?
            .read_at(BLOCK, 4096)
            .await?
            .as_ref(),
        changed
    );
    assert_eq!(b.image.read_at(BLOCK, 4096).await?.as_ref(), &[0x3c; 4096]);
    assert_eq!(
        open(dir).await?.read_at(BLOCK, 4096).await?.as_ref(),
        &[0x3c; 4096]
    );
    Ok(())
}

#[tokio::test]
async fn hybrid_rewrites_never_modify_slot() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let dir = tmp.path();
    let (target, info) = fixture(dir).await?;
    assert_eq!(
        request(dir, info["token"].as_u64().unwrap(), BLOCK, 1).await?,
        1
    );
    target.image.write_at(BLOCK + 512, &[0x24; 512]).await?;
    target.image.write_at(BLOCK + 3584, &[0x15; 1024]).await?;
    let mut expected = [0x3c; 8192];
    expected[512..1024].fill(0x24);
    expected[3584..4608].fill(0x15);
    expected[4608..].fill(0x7a);
    checkpoint(&target, dir).await?;
    let mut content = [0; 4096];
    fs::File::open(info["path"].as_str().unwrap())?
        .read_exact_at(&mut content, info["offset"].as_u64().unwrap())?;
    assert_eq!(content, [0x3c; 4096]);
    assert_eq!(
        open(dir).await?.read_at(BLOCK, 8192).await?.as_ref(),
        expected
    );
    Ok(())
}

#[tokio::test]
async fn rejected_or_cancelled_slot_cannot_expose_data() -> Result<()> {
    for op in [0, 2] {
        let tmp = tempfile::tempdir()?;
        let dir = tmp.path();
        let (target, info) = fixture(dir).await?;
        assert_eq!(
            request(dir, info["token"].as_u64().unwrap(), BLOCK, op).await?,
            0
        );
        assert_eq!(
            target.image.read_at(BLOCK, 4096).await?.as_ref(),
            &[0; 4096]
        );
        if op == 2 {
            target.image.write_at(BLOCK, &[0x3c; 4096]).await?;
        }
        checkpoint(&target, dir).await?;
        let mut content = [1; 4096];
        fs::File::open(info["path"].as_str().unwrap())?
            .read_exact_at(&mut content, info["offset"].as_u64().unwrap())?;
        assert_eq!(content, [0; 4096]);
        let expected = if op == 2 { 0x3c } else { 0 };
        assert_eq!(
            open(dir).await?.read_at(BLOCK, 4096).await?.as_ref(),
            &[expected; 4096]
        );
        assert!(reserve(target, dir).await.is_err());
    }
    Ok(())
}

#[tokio::test]
async fn malformed_or_interrupted_commit_blocks_publication() -> Result<()> {
    for (wrong_key, logical, op) in [
        (1, BLOCK, 1),
        (0, BLOCK + 512, 1),
        (0, SIZE, 1),
        (0, BLOCK, 3),
        (0, BLOCK, 1),
    ] {
        let tmp = tempfile::tempdir()?;
        let dir = tmp.path();
        let (target, info) = fixture(dir).await?;
        let token = info["token"].as_u64().unwrap() ^ wrong_key;
        if request(dir, token, logical, op).await? == 1 {
            assert_eq!((wrong_key, logical, op), (0, BLOCK, 1));
            assert!(target
                .image
                .native_snapshot_with_boundary(&dir.join("image.json"), |step| {
                    ensure!(step != "after-index-write", "injected interruption");
                    Ok(())
                })
                .await
                .is_err());
        } else {
            assert!(target.check_upper().is_err());
            assert!(pre_seal(&target).is_err());
        }
        drop(target);
        assert!(open(dir).await.is_err());
        let old = branch(&dir.join("stable"), &dir.join("base.json")).await?;
        assert_eq!(old.image.read_at(BLOCK, 4096).await?.as_ref(), &[0; 4096]);
    }
    Ok(())
}
