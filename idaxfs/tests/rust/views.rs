use incremental_dax::{
    catalog::{LayerCatalog, LayerId},
    shared_pages::SharedPageStore,
    sources::{LayerSource, PageId, PagePreparer},
};
use std::{
    fs,
    io::Write,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::PathBuf,
    process::Command,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};
struct Counting {
    count: PathBuf,
    fail: AtomicUsize,
}
impl LayerSource for Counting {
    fn read(&self, offset: u64, length: usize) -> anyhow::Result<Vec<u8>> {
        if self.fail.fetch_add(1, Ordering::SeqCst) == 0 {
            anyhow::bail!("injected prepare failure");
        }
        let mut file = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.count)?;
        file.write_all(b"prepared\n")?;
        Ok(vec![19 + (offset / 4096) as u8; length])
    }
}
fn store(root: &std::path::Path, fail: usize) -> anyhow::Result<SharedPageStore> {
    let cat = LayerCatalog::new(root)?;
    let prep = Arc::new(PagePreparer::new(cat)?);
    prep.attach(
        LayerId(1),
        Arc::new(Counting {
            count: root.join("count"),
            fail: AtomicUsize::new(fail),
        }),
    )?;
    Ok(SharedPageStore::new(prep))
}
fn input(root: &std::path::Path) -> anyhow::Result<()> {
    let cat = LayerCatalog::new(root)?;
    let path = root.join("encoded");
    fs::write(&path, b"source")?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    cat.register_encoded("source", &path, 8192, "test-reader")?;
    Ok(())
}
fn wait(path: &std::path::Path) {
    let start = Instant::now();
    while !path.exists() {
        assert!(
            start.elapsed() < Duration::from_secs(20),
            "timed out: {}",
            path.display()
        );
        std::thread::sleep(Duration::from_millis(5));
    }
}
#[test]
fn process_worker() -> anyhow::Result<()> {
    let Some(root) = std::env::var_os("DAX_WORKER_ROOT") else {
        return Ok(());
    };
    let root = PathBuf::from(root);
    let id = std::env::var("DAX_WORKER_ID")?;
    let mapping = store(&root, 1)?
        .acquire(PageId {
            layer: LayerId(1),
            offset: 0,
        })?
        .map()?;
    assert!(mapping.bytes().iter().all(|b| *b == 19));
    fs::write(
        root.join(format!("ready-{id}")),
        fs::metadata(&mapping.region().path)?.ino().to_string(),
    )?;
    wait(&root.join("inspect"));
    let maps = fs::read_to_string("/proc/self/smaps")?;
    let target = mapping.region().path.to_str().unwrap();
    let mut active = false;
    let mut shared = 0u64;
    for line in maps.lines() {
        if line.contains('-') && line.contains(" r") {
            active = line.contains(target);
        }
        if active && (line.starts_with("Shared_Clean:") || line.starts_with("Shared_Dirty:")) {
            shared += line.split_whitespace().nth(1).unwrap().parse::<u64>()?;
        }
    }
    fs::write(root.join(format!("shared-{id}")), shared.to_string())?;
    wait(&root.join("release"));
    Ok(())
}
#[test]
fn multiple_processes_prepare_once_and_share_residency() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    input(tmp.path())?;
    let mut children = Vec::new();
    for id in 0..6 {
        children.push(
            Command::new(std::env::current_exe()?)
                .args(["--exact", "process_worker"])
                .env("DAX_WORKER_ROOT", tmp.path())
                .env("DAX_WORKER_ID", id.to_string())
                .spawn()?,
        );
    }
    for id in 0..6 {
        wait(&tmp.path().join(format!("ready-{id}")));
    }
    let first = fs::read_to_string(tmp.path().join("ready-0"))?;
    for id in 1..6 {
        assert_eq!(
            first,
            fs::read_to_string(tmp.path().join(format!("ready-{id}")))?
        );
    }
    assert_eq!(fs::read_to_string(tmp.path().join("count"))?, "prepared\n");
    fs::write(tmp.path().join("inspect"), b"")?;
    for id in 0..6 {
        let path = tmp.path().join(format!("shared-{id}"));
        wait(&path);
        assert!(fs::read_to_string(path)?.parse::<u64>()? >= 4);
    }
    fs::write(tmp.path().join("release"), b"")?;
    for mut child in children {
        assert!(child.wait()?.success());
    }
    println!(
        "6 processes: one preparation, identical inode, each mapping shared resident >= 4 KiB"
    );
    Ok(())
}
#[test]
fn thread_wait_failure_retry_and_release() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    input(tmp.path())?;
    let store = store(tmp.path(), 0)?;
    let page = PageId {
        layer: LayerId(1),
        offset: 0,
    };
    assert!(store.acquire(page).is_err());
    assert!(!tmp.path().join("pages/1-0.data").exists());
    let tasks: Vec<_> = (0..16)
        .map(|_| {
            let store = store.clone();
            std::thread::spawn(move || {
                let map = store.acquire(page).unwrap().map().unwrap();
                assert_eq!(map.bytes(), &[19; 4096]);
                fs::metadata(&map.region().path).unwrap().ino()
            })
        })
        .collect();
    let inodes: Vec<_> = tasks.into_iter().map(|t| t.join().unwrap()).collect();
    assert!(inodes.iter().all(|i| *i == inodes[0]));
    assert_eq!(fs::read_to_string(tmp.path().join("count"))?, "prepared\n");
    let a = store.acquire(page)?.map()?;
    let b = store.acquire(page)?.map()?;
    drop(a);
    assert_eq!(b.bytes(), &[19; 4096]);
    let different = store
        .acquire(PageId {
            layer: LayerId(1),
            offset: 4096,
        })?
        .map()?;
    assert_eq!(different.bytes(), &[20; 4096]);
    Ok(())
}
