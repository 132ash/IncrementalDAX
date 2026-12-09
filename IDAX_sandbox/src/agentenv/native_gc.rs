//! Bounded collection within registered, owned native runtime directories.
//!
//! Published/paused artifacts and the base cache own separate hardlinks. They
//! are outside the candidate namespace; shared flock leases additionally keep
//! their inodes busy. Runtime transactions exclude collection until their new
//! image root and complete VMM binding set have both been registered.
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet, VecDeque},
    ffi::CString,
    fs::{self, File, OpenOptions, ReadDir},
    io::Write,
    os::{
        fd::{AsRawFd, FromRawFd},
        unix::fs::{MetadataExt, OpenOptionsExt},
    },
    path::{Path, PathBuf},
    sync::{Arc, Condvar, Mutex, OnceLock},
    time::{Duration, Instant},
};

fn read_json(path: &Path) -> Result<Value> {
    ensure!(fs::metadata(path)?.len() <= 1 << 20, "GC metadata bound");
    Ok(serde_json::from_slice(&fs::read(path)?)?)
}

fn flag(name: &str) -> Result<bool> {
    match std::env::var(name).as_deref() {
        Ok("on") | Err(_) => Ok(true),
        Ok("off") => Ok(false),
        _ => anyhow::bail!("{name} must be on or off"),
    }
}

fn syscall(result: libc::c_int, operation: &str) -> Result<libc::c_int> {
    if result < 0 {
        return Err(std::io::Error::last_os_error()).context(operation.to_owned());
    }
    Ok(result)
}

fn candidate(directory: &Path, name: &str) -> bool {
    if directory.file_name().is_some_and(|n| n == "idax") {
        return name.starts_with("source-")
            || matches!(name, "root.json" | "image.json" | "idax.json");
    }
    if directory.file_name().is_some_and(|n| n == "idax-restored") {
        return name.starts_with("source-");
    }
    matches!(name, "upper.data" | "upper.index")
        || ((name.starts_with("upper-") || name.starts_with("compact-"))
            && (name.ends_with(".data") || name.ends_with(".index")))
        || (name.starts_with("index-") && (name.ends_with(".json") || name.ends_with(".nodes")))
        || (name.starts_with("snapshot-") && name.ends_with(".json"))
}

#[derive(Default)]
struct Roots {
    paths: BTreeSet<PathBuf>,
    bindings: BTreeSet<PathBuf>,
}

struct Scope {
    work: PathBuf,
    retired: bool,
    busy: usize,
    bindings: BTreeSet<PathBuf>,
    directories: Vec<(PathBuf, (u64, u64))>,
    cursor: usize,
    scan: Option<ReadDir>,
}
type Candidate = (PathBuf, String, (u64, u64));

impl Scope {
    fn roots(&self) -> Result<Roots> {
        if self.retired {
            return Ok(Roots::default());
        }
        let config = self.work.join("native/image.json");
        let image = read_json(&config)?;
        let mut roots = Roots {
            bindings: self.bindings.iter().map(fs::canonicalize).collect::<std::io::Result<_>>()?,
            ..Default::default()
        };
        roots.paths.insert(config);
        for key in ["data", "index"] {
            if let Some(path) = image["upper"][key].as_str().filter(|s| !s.is_empty()) {
                roots.paths.insert(fs::canonicalize(path)?);
            }
        }
        let root = PathBuf::from(
            image["nativeIndex"]
                .as_str()
                .context("GC requires native root")?,
        );
        let value = read_json(&root)?;
        roots.paths.insert(fs::canonicalize(root)?);
        for kind in ["sources", "nodes"] {
            for source in value[kind]
                .as_array()
                .context("GC source table")?
                .iter()
                .filter(|s| !s.is_null())
            {
                let path = PathBuf::from(source["path"].as_str().context("GC source path")?);
                ensure!(path.is_absolute(), "GC refuses relative resource path");
                roots.paths.insert(fs::canonicalize(path)?);
            }
        }
        Ok(roots)
    }

    // At most one directory entry per call, including non-candidate entries.
    fn next(&mut self) -> Result<Option<Candidate>> {
        if self.directories.is_empty() {
            return Ok(None);
        }
        let (directory, identity) = &self.directories[self.cursor];
        if self.scan.is_none() {
            self.scan = Some(fs::read_dir(directory)?);
        }
        if let Some(entry) = self.scan.as_mut().unwrap().next() {
            let entry = entry?;
            let name = entry.file_name();
            if let Some(name) = name.to_str() {
                if candidate(directory, name) {
                    return Ok(Some((directory.clone(), name.to_owned(), *identity)));
                }
            }
        } else {
            self.scan = None;
            self.cursor = (self.cursor + 1) % self.directories.len();
        }
        Ok(None)
    }
}

#[derive(Default)]
struct Pool {
    scopes: BTreeMap<PathBuf, Scope>,
    order: VecDeque<PathBuf>,
    pending: BTreeSet<PathBuf>,
}

impl Pool {
    fn collect(&mut self, budget: usize) -> Value {
        let started = Instant::now();
        let mut roots = BTreeMap::new();
        let mut removed = Vec::new();
        let mut directories = BTreeMap::<PathBuf, File>::new();
        let (
            mut scanned,
            mut examined,
            mut busy,
            mut live,
            mut binding,
            mut bytes,
            mut inodes,
            mut blocks,
        ) = (0, 0, 0, 0, 0, 0u64, 0, 0u64);
        let mut errors = Vec::new();
        let mut already_removed = 0;
        for _ in 0..budget {
            let Some(work) = self.order.pop_front() else {
                break;
            };
            self.order.push_back(work.clone());
            let scope = self.scopes.get_mut(&work).unwrap();
            if scope.busy != 0 {
                continue;
            }
            if !roots.contains_key(&work) {
                match scope.roots() {
                    Ok(value) => {
                        roots.insert(work.clone(), Some(value));
                    }
                    Err(error) => {
                        errors.push(format!("{}: {error:#}", work.display()));
                        roots.insert(work.clone(), None);
                    }
                }
            }
            let Some(protected) = &roots[&work] else {
                continue;
            };
            scanned += 1;
            let candidate = match scope.next() {
                Ok(Some(value)) => value,
                Ok(None) => {
                    if scope.retired && scope.scan.is_none() {
                        let done = match fs::remove_dir(&scope.work) {
                            Ok(()) => true,
                            Err(error) => error.kind() == std::io::ErrorKind::NotFound,
                        };
                        if done {
                            self.scopes.remove(&work);
                            self.order.retain(|p| p != &work);
                            self.pending.retain(|p| !p.starts_with(&work));
                        }
                    }
                    continue;
                }
                Err(error) => {
                    if scope.retired && !scope.work.exists() {
                        self.scopes.remove(&work);
                        self.order.retain(|p| p != &work);
                        self.pending.retain(|p| !p.starts_with(&work));
                        continue;
                    }
                    errors.push(error.to_string());
                    continue;
                }
            };
            let retired = scope.retired;
            examined += 1;
            let (directory, name, directory_identity) = candidate;
            let path = directory.join(&name);
            if protected.paths.contains(&path) {
                live += 1;
                self.pending.remove(&path);
                continue;
            }
            if protected.bindings.contains(&path) {
                binding += 1;
                self.pending.remove(&path);
                continue;
            }
            self.pending.insert(path.clone());
            let result = (|| -> Result<bool> {
                let parent = OpenOptions::new()
                    .read(true)
                    .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
                    .open(&directory)?;
                let st = parent.metadata()?;
                ensure!(
                    (st.dev(), st.ino()) == directory_identity,
                    "GC directory identity changed"
                );
                let name = CString::new(name.as_bytes())?;
                let mut before: libc::stat = unsafe { std::mem::zeroed() };
                syscall(
                    unsafe {
                        libc::fstatat(
                            parent.as_raw_fd(),
                            name.as_ptr(),
                            &mut before,
                            libc::AT_SYMLINK_NOFOLLOW,
                        )
                    },
                    "GC candidate stat",
                )?;
                if before.st_mode & libc::S_IFMT != libc::S_IFREG {
                    return Ok(false);
                }
                let raw = unsafe {
                    libc::openat(
                        parent.as_raw_fd(),
                        name.as_ptr(),
                        libc::O_RDONLY | libc::O_CLOEXEC | libc::O_NOFOLLOW,
                    )
                };
                let raw = syscall(raw, "GC candidate open")?;
                let file = unsafe { File::from_raw_fd(raw) };
                let st = file.metadata()?;
                ensure!(
                    (st.dev(), st.ino()) == (before.st_dev, before.st_ino),
                    "GC candidate identity changed"
                );
                if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
                    let error = std::io::Error::last_os_error();
                    if error.kind() == std::io::ErrorKind::WouldBlock {
                        busy += 1;
                        return Ok(false);
                    }
                    return Err(error.into());
                }
                let mut after: libc::stat = unsafe { std::mem::zeroed() };
                syscall(
                    unsafe {
                        libc::fstatat(
                            parent.as_raw_fd(),
                            name.as_ptr(),
                            &mut after,
                            libc::AT_SYMLINK_NOFOLLOW,
                        )
                    },
                    "GC unlink stat",
                )?;
                ensure!(
                    (after.st_dev, after.st_ino) == (st.dev(), st.ino()),
                    "GC unlink identity changed"
                );
                syscall(
                    unsafe { libc::unlinkat(parent.as_raw_fd(), name.as_ptr(), 0) },
                    "GC unlink",
                )?;
                bytes += st.len();
                if after.st_nlink == 1 {
                    inodes += 1;
                    blocks += st.blocks() * 512;
                }
                removed.push(path.display().to_string());
                directories.insert(directory, parent);
                Ok(true)
            })();
            match result {
                Ok(true) => {
                    self.pending.remove(&path);
                }
                Ok(false) => {}
                Err(error)
                    if retired
                        && error
                            .downcast_ref::<std::io::Error>()
                            .is_some_and(|e| e.kind() == std::io::ErrorKind::NotFound) =>
                {
                    // The final RAM ancestor can destroy its TempDir while
                    // this retired native bundle still has cached dir entries.
                    // Do not attribute another owner's unlink or blocks to GC.
                    already_removed += 1;
                    self.pending.remove(&path);
                }
                Err(error) => {
                    errors.push(format!("{}: {error:#}", path.display()));
                }
            }
        }
        for directory in directories.values() {
            if let Err(error) = directory.sync_all() {
                errors.push(error.to_string());
            }
        }
        json!({"scanned_entries":scanned,"examined":examined,"removed_files":removed.len(),
            "already_removed":already_removed,
            "removed_bytes":bytes,"reclaimed_unique_inodes":inodes,"reclaimed_disk_blocks_bytes":blocks,
            "busy_skipped":busy,"pinned_by_live_root_count":live,"pinned_by_binding_ref_count":binding,
            "pending_candidates":self.pending.len(),"pending_scope":"discovered candidates; directory discovery is incremental",
            "elapsed_ns":started.elapsed().as_nanos() as u64,"removed":removed,"errors":errors})
    }
}

struct Service {
    pool: Mutex<Pool>,
    wake: Condvar,
    budget: usize,
    interval: Duration,
    trace: Option<PathBuf>,
}
static SERVICE: OnceLock<Arc<Service>> = OnceLock::new();

fn service() -> Result<&'static Arc<Service>> {
    let budget: usize = std::env::var("IDAX_NATIVE_GC_BUDGET")
        .unwrap_or_else(|_| "64".into())
        .parse()?;
    let interval: u64 = std::env::var("IDAX_NATIVE_GC_INTERVAL_MS")
        .unwrap_or_else(|_| "1000".into())
        .parse()?;
    ensure!(
        (1..=4096).contains(&budget) && (10..=60000).contains(&interval),
        "native GC budget/interval bound"
    );
    Ok(SERVICE.get_or_init(|| {
        let service = Arc::new(Service {
            pool: Mutex::new(Pool::default()),
            wake: Condvar::new(),
            budget,
            interval: Duration::from_millis(interval),
            trace: std::env::var_os("IDAX_NATIVE_GC_TRACE").map(PathBuf::from),
        });
        let worker = service.clone();
        std::thread::Builder::new()
            .name("idax-native-gc".into())
            .stack_size(256 << 10)
            .spawn(move || loop {
                let guard = worker.pool.lock().unwrap();
                let (mut pool, _) = worker.wake.wait_timeout(guard, worker.interval).unwrap();
                if pool.scopes.is_empty() {
                    continue;
                }
                let result = pool.collect(worker.budget);
                drop(pool);
                if let Some(path) = &worker.trace {
                    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(path) {
                        if let Ok(mut bytes) = serde_json::to_vec(&result) {
                            bytes.push(b'\n');
                            let _ = file.write_all(&bytes);
                        }
                    }
                }
            })
            .expect("native GC maintenance thread");
        service
    }))
}

pub(crate) fn wake() {
    if let Some(service) = SERVICE.get() {
        service.wake.notify_one();
    }
}

/// A managed snapshot's native bundle has a shorter lifetime than the RAM
/// ancestry directory. Clones share this guard; publication and paused state
/// retain it. Only the final owner may retire that bundle for bounded GC.
#[derive(Debug)]
pub(crate) struct BundleGuard {
    path: PathBuf,
    identity: (u64, u64),
}
impl BundleGuard {
    pub(crate) fn new(metadata: Option<&Path>) -> Option<Arc<Self>> {
        if !flag("IDAX_NATIVE_GC").ok()? {
            return None;
        }
        let path = metadata?.parent()?.to_path_buf();
        if path.file_name()? != "idax" {
            return None;
        }
        let st = fs::symlink_metadata(&path).ok()?;
        if !st.is_dir() {
            return None;
        }
        Some(Arc::new(Self {
            path,
            identity: (st.dev(), st.ino()),
        }))
    }
}
impl Drop for BundleGuard {
    fn drop(&mut self) {
        if let Some(service) = SERVICE.get() {
            let mut pool = service.pool.lock().unwrap();
            if !pool.scopes.contains_key(&self.path) {
                pool.scopes.insert(
                    self.path.clone(),
                    Scope {
                        work: self.path.clone(),
                        retired: true,
                        busy: 0,
                        bindings: BTreeSet::new(),
                        directories: vec![(self.path.clone(), self.identity)],
                        cursor: 0,
                        scan: None,
                    },
                );
                pool.order.push_back(self.path.clone());
            }
            service.wake.notify_one();
        }
    }
}

pub(crate) struct Registration {
    work: Option<PathBuf>,
}
impl Registration {
    pub(crate) fn new(work: &Path) -> Result<Self> {
        if !flag("IDAX_NATIVE_GC")? {
            return Ok(Self { work: None });
        }
        let service = service()?;
        let work = work.canonicalize()?;
        let mut pool = service.pool.lock().unwrap();
        ensure!(
            !pool.scopes.contains_key(&work),
            "duplicate native GC owner"
        );
        pool.scopes.insert(
            work.clone(),
            Scope {
                work: work.clone(),
                retired: false,
                busy: 1,
                bindings: BTreeSet::new(),
                directories: Vec::new(),
                cursor: 0,
                scan: None,
            },
        );
        pool.order.push_back(work.clone());
        Ok(Self { work: Some(work) })
    }

    pub(crate) fn ready(&self) -> Result<()> {
        let Some(work) = &self.work else {
            return Ok(());
        };
        let mut directories = Vec::new();
        for name in ["native", "idax-restored"] {
            let path = work.join(name);
            if path.is_dir() {
                let st = fs::symlink_metadata(&path)?;
                directories.push((path, (st.dev(), st.ino())));
            }
        }
        let metadata = work.join("idax-restored/idax.json");
        let bindings = if metadata.exists() {
            read_json(&metadata)?["bindings"].clone()
        } else {
            json!([])
        };
        self.bindings(&bindings)?;
        let mut pool = SERVICE.get().unwrap().pool.lock().unwrap();
        let scope = pool.scopes.get_mut(work).unwrap();
        scope.directories = directories;
        scope.busy -= 1;
        Ok(())
    }

    pub(crate) fn bindings(&self, rows: &Value) -> Result<()> {
        let Some(work) = &self.work else {
            return Ok(());
        };
        let mut paths = BTreeSet::new();
        for row in rows.as_array().context("GC live bindings")? {
            let path = PathBuf::from(row["path"].as_str().context("GC binding path")?);
            ensure!(path.is_absolute(), "GC binding must be absolute");
            paths.insert(path);
        }
        SERVICE
            .get()
            .unwrap()
            .pool
            .lock()
            .unwrap()
            .scopes
            .get_mut(work)
            .unwrap()
            .bindings = paths;
        Ok(())
    }

    pub(crate) fn hold(&self) -> Transaction<'_> {
        if let Some(work) = &self.work {
            SERVICE
                .get()
                .unwrap()
                .pool
                .lock()
                .unwrap()
                .scopes
                .get_mut(work)
                .unwrap()
                .busy += 1;
        }
        Transaction(self)
    }

    /// Stop collection before the lifecycle owner can remove its TempDir.
    /// Detached blocking calls may retain this registration past stop/Drop;
    /// keep their scope busy until the final Arc unregisters it. This is only
    /// for shutdown, never a way to ignore missing roots in a live runtime.
    pub(crate) fn quiesce(&self) {
        if let Some(work) = &self.work {
            SERVICE
                .get()
                .unwrap()
                .pool
                .lock()
                .unwrap()
                .scopes
                .get_mut(work)
                .unwrap()
                .busy += 1;
        }
    }
}
pub(crate) struct Transaction<'a>(&'a Registration);
impl Drop for Transaction<'_> {
    fn drop(&mut self) {
        if let Some(work) = &self.0.work {
            SERVICE
                .get()
                .unwrap()
                .pool
                .lock()
                .unwrap()
                .scopes
                .get_mut(work)
                .unwrap()
                .busy -= 1;
            wake();
        }
    }
}
impl Drop for Registration {
    fn drop(&mut self) {
        if let Some(work) = &self.work {
            let mut pool = SERVICE.get().unwrap().pool.lock().unwrap();
            pool.scopes.remove(work);
            pool.order.retain(|p| p != work);
            pool.pending.retain(|p| !p.starts_with(work));
            // The existing TempDir lifecycle owns whole-directory deletion.
            // Never race a still-stopping broker by sweeping retired runtimes.
        }
        wake();
    }
}

#[cfg(test)]
pub(crate) struct TestCollector(Pool);
#[cfg(test)]
impl TestCollector {
    pub(crate) fn new(work: &Path) -> Result<Self> {
        let work = work.canonicalize()?;
        let directory = work.join("native");
        let st = fs::metadata(&directory)?;
        let mut pool = Pool::default();
        pool.order.push_back(work.clone());
        pool.scopes.insert(
            work.clone(),
            Scope {
                work,
                retired: false,
                busy: 0,
                bindings: BTreeSet::new(),
                directories: vec![(directory, (st.dev(), st.ino()))],
                cursor: 0,
                scan: None,
            },
        );
        Ok(Self(pool))
    }
    pub(crate) fn collect(&mut self, budget: usize) -> Value {
        self.0.collect(budget)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    fn fixture() -> (tempfile::TempDir, Pool) {
        let temp = tempfile::tempdir().unwrap();
        let work = temp.path().join("runtime");
        fs::create_dir_all(work.join("native")).unwrap();
        fs::create_dir_all(work.join("idax-restored")).unwrap();
        let base = temp.path().join("external-base.data");
        fs::write(&base, b"base bytes").unwrap();
        let native = work.join("native");
        fs::write(native.join("upper-live.data"), b"live bytes").unwrap();
        fs::write(native.join("upper-live.index"), b"live index").unwrap();
        fs::write(native.join("index-live.nodes"), b"node bytes").unwrap();
        fs::write(
            native.join("index-live.json"),
            serde_json::to_vec(&json!({
            "sources":[{"path":base}],"nodes":[{"path":native.join("index-live.nodes")}]}))
            .unwrap(),
        )
        .unwrap();
        fs::write(
            native.join("image.json"),
            serde_json::to_vec(&json!({
            "nativeIndex":native.join("index-live.json"),"upper":{
            "data":native.join("upper-live.data"),"index":native.join("upper-live.index")}}))
            .unwrap(),
        )
        .unwrap();
        let directories = [native, work.join("idax-restored")]
            .into_iter()
            .map(|p| {
                let s = fs::metadata(&p).unwrap();
                (p, (s.dev(), s.ino()))
            })
            .collect();
        let mut pool = Pool::default();
        pool.order.push_back(work.clone());
        pool.scopes.insert(
            work.clone(),
            Scope {
                work,
                retired: false,
                busy: 0,
                bindings: BTreeSet::new(),
                directories,
                cursor: 0,
                scan: None,
            },
        );
        (temp, pool)
    }

    #[test]
    fn directory_aliases_preserve_live_roots_and_bindings() -> Result<()> {
        let (temp, mut pool) = fixture();
        let work = temp.path().join("runtime");
        let alias = temp.path().join("alias"); symlink(&work, &alias)?;
        let native = work.join("native");
        for name in ["image.json", "index-live.json"] {
            let path = native.join(name);
            let value = fs::read_to_string(&path)?
                .replace(work.to_str().unwrap(), alias.to_str().unwrap());
            fs::write(path, value)?;
        }
        let bound = work.join("idax-restored/source-held"); fs::write(&bound, b"held")?;
        pool.scopes.get_mut(&work).unwrap().bindings.insert(alias.join("idax-restored/source-held"));
        let dead = native.join("upper-dead.data"); fs::write(&dead, b"dead")?;
        for _ in 0..4 {
            assert_eq!(pool.collect(64)["errors"], json!([]));
        }
        assert!(!dead.exists() && bound.exists());
        for name in ["upper-live.data", "upper-live.index", "index-live.json", "index-live.nodes"] {
            assert!(native.join(name).exists(), "live alias was collected: {name}");
        }
        Ok(())
    }

    #[test]
    fn stopping_registration_excludes_gc_until_last_detached_owner_drops() -> Result<()> {
        let (temp, _) = fixture();
        let work = temp.path().join("runtime");
        let owner = Arc::new(Registration::new(&work)?);
        owner.ready()?;
        let detached = owner.clone();
        owner.quiesce();
        drop(owner);
        fs::remove_dir_all(&work)?;
        {
            let mut pool = SERVICE.get().unwrap().pool.lock().unwrap();
            assert!(pool.scopes[&work].busy > 0);
            assert_eq!(pool.collect(64)["errors"], json!([]));
        }
        drop(detached);
        assert!(!SERVICE
            .get()
            .unwrap()
            .pool
            .lock()
            .unwrap()
            .scopes
            .contains_key(&work));
        Ok(())
    }

    #[test]
    fn concurrent_retired_directory_cleanup_is_idempotent_but_live_loss_is_an_error() {
        for retired in [false, true] {
            let (temp, mut pool) = fixture();
            let work = temp.path().join("runtime");
            let native = work.join("native");
            let dead: Vec<_> = (0..80)
                .map(|n| native.join(format!("upper-dead-{n}.data")))
                .collect();
            for path in &dead {
                fs::write(path, b"dead").unwrap();
            }
            // Populate the OS ReadDir buffer, then simulate the independent
            // TempDir owner unlinking entries before the collector opens them.
            let mut scan = fs::read_dir(&native).unwrap();
            scan.next().unwrap().unwrap();
            let scope = pool.scopes.get_mut(&work).unwrap();
            scope.scan = Some(scan);
            scope.retired = retired;
            if retired {
                fs::remove_dir_all(&work).unwrap();
            } else {
                for path in &dead {
                    fs::remove_file(path).unwrap();
                }
            }
            let result = pool.collect(64);
            assert!(result["examined"].as_u64().unwrap() > 0, "{result}");
            assert_eq!(result["removed_files"], 0);
            assert_eq!(result["reclaimed_disk_blocks_bytes"], 0);
            if retired {
                assert!(result["already_removed"].as_u64().unwrap() > 0, "{result}");
                assert!(result["errors"].as_array().unwrap().is_empty(), "{result}");
            } else {
                assert_eq!(result["already_removed"], 0);
                assert!(!result["errors"].as_array().unwrap().is_empty(), "{result}");
                assert!(native.join("upper-live.data").exists());
            }
            assert_eq!(
                fs::read(temp.path().join("external-base.data")).unwrap(),
                b"base bytes"
            );
        }
    }

    #[test]
    fn bounded_gc_preserves_roots_bindings_snapshots_and_busy_leases() {
        let (temp, mut pool) = fixture();
        let work = temp.path().join("runtime");
        let native = work.join("native");
        for n in 0..300 {
            fs::write(native.join(format!("upper-{n}.data")), vec![n as u8; 4096]).unwrap();
        }
        let bound = work.join("idax-restored/source-held");
        fs::write(&bound, b"token bytes").unwrap();
        pool.scopes
            .get_mut(&work)
            .unwrap()
            .bindings
            .insert(bound.clone());
        let busy_path = native.join("upper-busy.data");
        fs::write(&busy_path, b"paused bytes").unwrap();
        let lease = File::open(&busy_path).unwrap();
        assert_eq!(unsafe { libc::flock(lease.as_raw_fd(), libc::LOCK_SH) }, 0);
        let linked = native.join("upper-linked.data");
        fs::write(&linked, b"snapshot bytes").unwrap();
        let snapshot = temp.path().join("published.data");
        fs::hard_link(&linked, &snapshot).unwrap();
        let mut removed = 0;
        let mut busy_seen = false;
        for _ in 0..32 {
            let result = pool.collect(64);
            assert!(result["examined"].as_u64().unwrap() <= 64);
            assert!(result["scanned_entries"].as_u64().unwrap() <= 64);
            assert!(result["errors"].as_array().unwrap().is_empty(), "{result}");
            removed += result["removed_files"].as_u64().unwrap();
            busy_seen |= result["busy_skipped"].as_u64().unwrap() > 0;
        }
        assert_eq!(removed, 301);
        assert!(busy_seen);
        assert_eq!(fs::read(snapshot).unwrap(), b"snapshot bytes");
        assert_eq!(
            fs::read(temp.path().join("external-base.data")).unwrap(),
            b"base bytes"
        );
        assert!(bound.exists() && busy_path.exists() && native.join("upper-live.data").exists());
        drop(lease);
        pool.scopes.get_mut(&work).unwrap().bindings.clear();
        for _ in 0..4 {
            pool.collect(64);
        }
        assert!(!bound.exists() && !busy_path.exists());
    }

    #[test]
    fn transaction_corruption_and_symlink_fail_closed() {
        let (temp, mut pool) = fixture();
        let work = temp.path().join("runtime");
        let native = work.join("native");
        let dead = native.join("upper-dead.data");
        fs::write(&dead, b"dead").unwrap();
        symlink(
            temp.path().join("external-base.data"),
            native.join("upper-symlink.data"),
        )
        .unwrap();
        pool.scopes.get_mut(&work).unwrap().busy = 1;
        assert_eq!(pool.collect(64)["removed_files"], 0);
        assert!(dead.exists());
        pool.scopes.get_mut(&work).unwrap().busy = 0;
        let config = fs::read(native.join("image.json")).unwrap();
        fs::write(native.join("image.json"), b"broken").unwrap();
        assert_eq!(pool.collect(64)["removed_files"], 0);
        assert!(dead.exists());
        fs::write(native.join("image.json"), config).unwrap();
        for _ in 0..4 {
            pool.collect(64);
        }
        assert!(!dead.exists());
        assert!(native.join("upper-symlink.data").is_symlink());
        assert_eq!(
            fs::read(temp.path().join("external-base.data")).unwrap(),
            b"base bytes"
        );
        // Replacing an owned directory must never redirect deletion outside it.
        let old = work.join("old-native");
        fs::rename(&native, &old).unwrap();
        symlink(&old, &native).unwrap();
        fs::write(old.join("upper-escape.data"), b"preserve").unwrap();
        for _ in 0..4 {
            assert_eq!(pool.collect(64)["removed_files"], 0);
        }
        assert!(old.join("upper-escape.data").exists());
    }
}
