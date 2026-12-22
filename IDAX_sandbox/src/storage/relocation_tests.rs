use super::*;
use overlaybd::shared_index::{CompactOptions, Compacted};
use std::os::unix::fs::PermissionsExt;

const PAGE: usize = 4096;

// Scale wave 2 by sixteen. The smaller branch has one unique page.
// One zero page and one partial page cannot be reused. Dead space still
// exceeds the unmodified auto threshold of 32 MiB.
const OLD: usize = 235378 / 16;
const LEFT: usize = 52255 / 16;
const COMMON: usize = 50726 / 16;
const SIZE: usize = (OLD + 1) * PAGE;

fn policy() -> CompactPolicy {
    CompactPolicy {
        mode: "auto".into(),
        selective: true,
        max_sources: 24,
        max_nodes: 24,
        min_liveness: 0.30,
        min_reclaim_bytes: 32 << 20,
    }
}

async fn branches(
    dir: &Path,
) -> Result<(
    Arc<SharedIndex>,
    Arc<SharedIndex>,
    Arc<SharedIndex>,
    Vec<u8>,
)> {
    let (base, mappings) = body(&dir.join("base"), SIZE, &[(OLD * PAGE, vec![71; PAGE])]).await?;
    let base = SharedIndex::build(
        &dir.join("base.json"),
        SIZE as u64,
        vec![Some(base)],
        &mappings,
    )?;
    let mut bytes = vec![71; SIZE];
    for (i, page) in bytes[..OLD * PAGE].chunks_exact_mut(PAGE).enumerate() {
        page.fill(if i == 1 { 0 } else { (i % 251 + 1) as u8 });
    }
    let (source, mut mappings) =
        body(&dir.join("old"), SIZE, &[(0, bytes[..OLD * PAGE].to_vec())]).await?;
    fs::hard_link(&source.path, dir.join("old-link"))?;
    for m in &mut mappings {
        m.tag = 1;
    }
    let old = base.updated(&dir.join("parent.json"), Some((1, source)), &mappings)?;
    let zero =
        |a: usize, b: usize| SegmentMapping::new((a * 8) as u64, ((b - a) * 8) as u32, 0, true, 0);
    let left = old.updated(&dir.join("left.json"), None, &[zero(LEFT, OLD)])?;
    let right = old.updated(
        &dir.join("right.json"),
        None,
        &[
            SegmentMapping::new(17, 1, 0, true, 0),
            zero(COMMON, LEFT),
            zero(LEFT + 1, OLD),
        ],
    )?;
    Ok((old, left, right, bytes))
}

fn options(path: &Path) -> Result<CompactOptions> {
    fs::create_dir(path)?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o700))?;
    Ok(CompactOptions {
        reuse_dir: Some(path.to_owned()),
        trace: true,
        defer: false,
    })
}

async fn capture(
    index: &SharedIndex,
    dir: &Path,
    flags: &CompactOptions,
    fail: bool,
) -> Result<Compacted> {
    fs::create_dir_all(dir)?;
    let (result, _) = index
        .compact_capture(
            &dir.join("index-new.json"),
            None,
            &policy(),
            flags,
            |point| {
                anyhow::ensure!(!fail || point != "compact-before-publish", "injected");
                Ok(())
            },
        )
        .await?;
    let mut result = result.expect("natural auto compaction");
    result.persist();
    result.publish_relocation();
    Ok(result)
}

#[test]
fn shared_capture_concurrent_publication_partial_failures_and_gc() -> Result<()> {
    runtime().block_on(async {
        let tmp = tempfile::tempdir()?;
        let dir = tmp.path();
        let (old, left, right, bytes) = branches(dir).await?;
        let flags = options(&dir.join("records"))?;
        let a = dir.join("a/native");
        let b = dir.join("b/native");
        let fail = dir.join("failed");
        assert!(capture(&left, &fail, &flags, true).await.is_err());
        assert_eq!(fs::read_dir(&fail)?.count(), 0);
        let (x, y) = tokio::join!(
            capture(&left, &a, &flags, false),
            capture(&right, &b, &flags, false)
        );
        let (x, y) = (x?, y?);
        let expected = |is_left| {
            let mut out = bytes.clone();
            if is_left {
                out[LEFT * PAGE..OLD * PAGE].fill(0);
            } else {
                out[17 * 512..18 * 512].fill(0);
                out[COMMON * PAGE..LEFT * PAGE].fill(0);
                out[(LEFT + 1) * PAGE..OLD * PAGE].fill(0);
            }
            out
        };
        compare(&old, &bytes).await?;
        compare(SharedIndex::open(&x.index.path)?.as_ref(), &expected(true)).await?;
        compare(SharedIndex::open(&y.index.path)?.as_ref(), &expected(false)).await?;
        let per_root = LEFT + COMMON + 1;
        let shared = COMMON - 2;
        assert_eq!(
            x.stats.read_bytes + y.stats.read_bytes,
            ((per_root - shared) * PAGE) as u64
        );
        assert_eq!(
            x.stats.copied_bytes + y.stats.copied_bytes,
            ((per_root - shared - 2) * PAGE) as u64
        );
        let (writer, reader, reader_left) = if x.stats.read_bytes == (LEFT * PAGE) as u64 {
            (&x, &y, false)
        } else {
            (&y, &x, true)
        };
        let first = serde_json::to_value(&writer.stats)?;
        let second = serde_json::to_value(&reader.stats)?;
        assert_eq!(first["reuse"]["state"], "miss");
        assert_eq!(second["reuse"]["state"], "hit");
        assert_eq!(second["reuse"]["reused_bytes"], shared * PAGE);
        assert_eq!(
            second["pre_sources"][1]["generation"],
            old.root.sources[1].as_ref().unwrap().generation
        );
        let manifest = reader
            .index
            .path
            .parent()
            .unwrap()
            .join(format!("migration-{}.csv", left.root.generation));
        let trace = fs::read_to_string(manifest)?;
        assert_eq!(
            trace.lines().filter(|line| line.ends_with(",1")).count(),
            shared
        );
        assert!(trace.lines().any(|line| line.contains(",-1,0,8,0")));
        // A failed reader must roll back only its own links and private files.
        assert!(capture(&left, &fail, &flags, true).await.is_err());
        assert_eq!(fs::read_dir(&fail)?.count(), 0);
        let writer_file = &writer.index.root.sources[2].as_ref().unwrap().path;
        let reader_file = &reader.index.root.sources[2].as_ref().unwrap().path;
        assert_eq!(
            fs::metadata(writer_file)?.ino(),
            fs::metadata(reader_file)?.ino()
        );
        assert_eq!(fs::metadata(writer_file)?.nlink(), 2);
        let writer_dir = writer.index.path.parent().unwrap();
        let mut gc = crate::native_gc_tests::TestCollector::new(writer_dir.parent().unwrap())?;
        fs::write(
            writer_dir.join("image.json"),
            serde_json::to_vec(&json!({"nativeIndex":old.path}))?,
        )?;
        for _ in 0..3 {
            assert_eq!(gc.collect(64)["errors"], json!([]));
        }
        assert!(!writer_file.exists());
        let held = fs::File::open(reader_file)?;
        assert_eq!(held.metadata()?.nlink(), 1);
        compare(
            SharedIndex::open(&reader.index.path)?.as_ref(),
            &expected(reader_left),
        )
        .await?;
        let retry = capture(&left, &fail, &flags, false).await?;
        assert_eq!(
            serde_json::to_value(&retry.stats)?["reuse"]["state"],
            "stale"
        );
        assert_eq!(retry.stats.read_bytes, (LEFT * PAGE) as u64);
        compare(&retry.index, &expected(true)).await?;
        fs::remove_file(reader_file)?;
        assert_eq!(held.metadata()?.nlink(), 0);
        drop(held);
        eprintln!(
            "per_root_bytes={} union_read={} copied={} shared={} writer={} reader={}",
            per_root * PAGE,
            x.stats.read_bytes + y.stats.read_bytes,
            x.stats.copied_bytes + y.stats.copied_bytes,
            shared * PAGE,
            first["reuse"],
            second["reuse"]
        );
        Ok(())
    })
}

#[test]
fn first_transition_only_then_auto_and_fallback_on_damaged_hint() -> Result<()> {
    runtime().block_on(async {
        let tmp = tempfile::tempdir()?;
        let dir = tmp.path();
        let (old, left, right, bytes) = branches(dir).await?;
        let deferred = CompactOptions {
            defer: true,
            ..Default::default()
        };
        let destination = dir.join("delayed.json");
        let (first, decision) = left
            .compact_capture(&destination, Some(&old.root), &policy(), &deferred, |_| {
                Ok(())
            })
            .await?;
        assert!(first.is_none() && !destination.exists());
        assert_eq!(decision["deferred"], json!([1]));
        let next = left.updated(&dir.join("next.json"), None, &[])?;
        let (due, decision) = next
            .compact_capture(&destination, Some(&left.root), &policy(), &deferred, |_| {
                Ok(())
            })
            .await?;
        assert_eq!(decision["deferred"], json!([]));
        let due = due.unwrap();
        let mut expected = bytes.clone();
        expected[LEFT * PAGE..OLD * PAGE].fill(0);
        compare(&due.index, &expected).await?;
        let baseline = capture(&right, &dir.join("plain"), &Default::default(), false).await?;
        assert_eq!(
            due.stats.read_bytes + baseline.stats.read_bytes,
            ((LEFT + COMMON + 1) * PAGE) as u64
        );
        eprintln!(
            "single_root_read={} copied={}",
            due.stats.read_bytes + baseline.stats.read_bytes,
            due.stats.copied_bytes + baseline.stats.copied_bytes
        );
        let hints = dir.join("hints");
        let flags = options(&hints)?;
        let writer = capture(&left, &dir.join("first"), &flags, false).await?;
        let hint = fs::read_dir(&hints)?.next().unwrap()?.path();
        let mut data = fs::read(&hint)?;
        data[0] ^= 1;
        fs::write(&hint, data)?;
        let fallback = capture(&right, &dir.join("second"), &flags, false).await?;
        assert_eq!(
            serde_json::to_value(&fallback.stats)?["reuse"]["state"],
            "stale"
        );
        assert_eq!(fallback.stats.read_bytes, baseline.stats.read_bytes);
        compare(&writer.index, &expected).await?;
        compare(&old, &bytes).await?;
        Ok(())
    })
}

// Scope experimental env vars to a child. Other tests use the same process
// for native_snapshot() and must keep their own policy.
#[test]
fn image_commit_recovery_and_reuse_after_writer_failure() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let dir = tmp.path();
    if std::env::var_os("IDAX_TEST_RELOCATION_CHILD").is_none() {
        let flags = options(&dir.join("records"))?;
        let status = std::process::Command::new(std::env::current_exe()?)
            .args(["--exact", "compact_tests::relocation_tests::image_commit_recovery_and_reuse_after_writer_failure"])
            .env("IDAX_TEST_RELOCATION_CHILD","1")
            .env("IDAX_COMPACT_DEFER","off")
            .env("IDAX_COMPACT_REUSE_DIR",flags.reuse_dir.unwrap())
            .status()?;
        assert!(status.success());
        return Ok(());
    }
    runtime().block_on(async {
        let (old, _, _, bytes) = branches(dir).await?;
        for (step, state) in ["failure", "ineligible", "miss", "hit"].iter().enumerate() {
            let mut expected = bytes.clone();
            expected[LEFT * PAGE..OLD * PAGE].fill(0);
            let work = dir.join(state);
            let image = image(&work, SIZE, Some(&old.path)).await?;
            let config = work.join("image.json");
            image
                .discard((LEFT * PAGE) as u64, ((OLD - LEFT) * PAGE) as u64)
                .await?;
            // A single private page plus header, index and trailer is itself
            // below 30%. Mixing private bytes into a reusable body is forbidden.
            let length = if step == 1 { PAGE } else { 8 * PAGE };
            expected[..length].fill(91 + step as u8);
            image.write_at(0, &expected[..length]).await?;
            let service = ImageService::from_config_path(work.join("global.json")).await?;
            if step == 0 {
                let result = image
                    .native_snapshot_with_boundary(&config, |point| {
                        anyhow::ensure!(point != "after-files-sync", "injected");
                        Ok(())
                    })
                    .await;
                assert!(result.is_err());
                drop(image);
                ImageFile::recover_native_snapshot(&config, &service).await?;
                let recovered = service.create_image_file(&config).await?;
                assert!(
                    recovered.read_at(0, SIZE).await?.as_ref() == expected,
                    "{state}"
                );
            } else {
                let result = image.native_snapshot(&config).await?;
                let stats = result.compaction.unwrap();
                assert_eq!(stats["reuse"]["state"], *state, "{stats}");
                if step == 1 {
                    assert_eq!(stats["plan"]["selected"], json!([1, 2]));
                } else if step == 3 {
                    assert_eq!(stats["read_bytes"], 0);
                    assert_eq!(stats["copied_bytes"], 0);
                }
                assert_eq!(result.block_index.unwrap()["compact_policy"]["reuse"], true);
                drop(image);
                let recovered = service.create_image_file(&result.snapshot_config).await?;
                assert!(
                    recovered.read_at(0, SIZE).await?.as_ref() == expected,
                    "{state}"
                );
                let reopened = service.create_image_file(&config).await?;
                assert!(
                    reopened.read_at(0, SIZE).await?.as_ref() == expected,
                    "{state}"
                );
            }
        }
        compare(&old, &bytes).await?;
        Ok(())
    })
}
