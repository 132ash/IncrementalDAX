//! A recoverable pool-to-OverlayBD task, including root publication and ACK.
use anyhow::{ensure, Context, Result};
use incremental_dax::overlay_upper::{recover_seal, OverlayUpper};
use incremental_dax::publication::{Request, Storage};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::BTreeSet,
    fs::{self, File},
    os::fd::AsRawFd,
    os::unix::fs::{FileExt, MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::{Arc, Condvar, Mutex},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

pub type Publisher = Arc<Mutex<Option<(PathBuf, Storage)>>>;
pub fn execute(publisher: &Publisher, catalog: &Path, request: Request) -> Result<Value> {
    let preload = matches!(&request, Request::Preload { .. });
    let started = Instant::now();
    let mut owner = publisher.lock().unwrap();
    let lock_ns = started.elapsed().as_nanos() as u64;
    let started = Instant::now();
    if owner.is_none() {
        *owner = Some((catalog.to_path_buf(), Storage::new(catalog)?));
    }
    let init_ns = started.elapsed().as_nanos() as u64;
    let (path, storage) = owner.as_mut().unwrap();
    ensure!(path == catalog, "publisher catalog changed");
    let mut value = storage.execute(request)?;
    if preload {
        value["publisher_init_ns"] = init_ns.into();
        value["publisher_lock_ns"] = lock_ns.into();
    }
    Ok(value)
}

#[derive(Clone, Serialize, Deserialize)]
pub struct Task {
    pub request_id: String,
    pub generation: u64,
    pub epoch: u64,
    pub length: u64,
    pub pool: PathBuf,
    pub pool_device: u64,
    pub pool_inode: u64,
    pub pages: PageRanges,
    pub dirty: PageRanges,
    #[serde(default)]
    pub membership_revision: u64,
    #[serde(default)]
    pub release_cache: bool,
    pub catalog: PathBuf,
    pub base: String,
    pub name: String,
    pub storage_tool: PathBuf,
    pub output: PathBuf,
    pub requested_ns: u64,
    // Deterministic test gates are files; removing one resumes the task.
    #[serde(default)]
    pub hold: Option<PathBuf>,
    #[serde(default)]
    pub fault: Option<String>,
}

impl Task {
    pub fn validate(&self) -> Result<()> {
        ensure!(
            !self.request_id.is_empty()
                && self.generation > 0
                && self.epoch > 0
                && self.length > 0
                && self.length % 4096 == 0,
            "invalid memory task identity"
        );
        self.pages.validate(self.length)?;
        self.dirty.validate(self.length)?;
        ensure!(
            self.membership_revision == 0 || self.membership_revision == self.pages.len(),
            "memory membership revision changed"
        );
        let mut member = 0;
        for &(start, length) in &self.dirty.0 {
            while member < self.pages.0.len()
                && self.pages.0[member].0 + self.pages.0[member].1 <= start
            {
                member += 1;
            }
            ensure!(
                member < self.pages.0.len()
                    && self.pages.0[member].0 <= start
                    && start + length <= self.pages.0[member].0 + self.pages.0[member].1,
                "dirty page outside memory view"
            );
        }
        Ok(())
    }
}

/// Compact frozen membership, retained as ranges through the pause path.
#[derive(Clone, Serialize)]
#[serde(transparent)]
pub struct PageRanges(Vec<(u64, u64)>);
impl PageRanges {
    fn validate(&self, length: u64) -> Result<()> {
        let mut end = 0;
        for &(start, size) in &self.0 {
            ensure!(
                start >= end
                    && start % 4096 == 0
                    && size > 0
                    && size % 4096 == 0
                    && start < length
                    && size <= length - start,
                "invalid memory page range"
            );
            end = start + size;
        }
        Ok(())
    }
    fn len(&self) -> u64 {
        self.0.iter().map(|r| r.1 / 4096).sum()
    }
    fn iter(&self) -> impl Iterator<Item = u64> + '_ {
        self.0
            .iter()
            .flat_map(|&(start, length)| (start..start + length).step_by(4096))
    }
    fn contains(&self, page: u64) -> bool {
        let index = self.0.partition_point(|r| r.0 <= page);
        index > 0 && page < self.0[index - 1].0 + self.0[index - 1].1
    }
}
impl FromIterator<u64> for PageRanges {
    fn from_iter<T: IntoIterator<Item = u64>>(pages: T) -> Self {
        let mut ranges: Vec<(u64, u64)> = Vec::new();
        for page in pages {
            if let Some(last) = ranges.last_mut().filter(|r| r.0 + r.1 == page) {
                last.1 += 4096;
            } else {
                ranges.push((page, 4096));
            }
        }
        Self(ranges)
    }
}
impl From<Vec<u64>> for PageRanges {
    fn from(pages: Vec<u64>) -> Self {
        pages.into_iter().collect()
    }
}
impl<'de> Deserialize<'de> for PageRanges {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        #[derive(Deserialize)]
        #[serde(untagged)]
        enum Entry {
            Page(u64),
            Run((u64, u64)),
        }
        let mut ranges: Vec<(u64, u64)> = Vec::new();
        for entry in Vec::<Entry>::deserialize(deserializer)? {
            let (start, length) = match entry {
                Entry::Page(p) => (p, 4096),
                Entry::Run(r) => r,
            };
            if start % 4096 != 0
                || length == 0
                || length % 4096 != 0
                || start.checked_add(length).is_none()
                || ranges.last().is_some_and(|r| r.0 + r.1 > start)
            {
                return Err(serde::de::Error::custom("invalid memory page run"));
            }
            if let Some(last) = ranges.last_mut().filter(|r| r.0 + r.1 == start) {
                last.1 += length;
            } else {
                ranges.push((start, length));
            }
        }
        Ok(Self(ranges))
    }
}

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos() as u64
}

pub fn save(path: &Path, value: &impl Serialize) -> Result<()> {
    incremental_dax::durable::write_json_profiled(path, value, 64 * 1024).map(|_| ())
}

pub struct MemorySave {
    pub task: Task,
    pub path: PathBuf,
    state: Mutex<Value>,
    changed: Condvar,
    publisher: Publisher,
}

impl MemorySave {
    #[cfg(test)]
    pub fn start(
        path: PathBuf,
        directory: PathBuf,
        upper: Option<OverlayUpper>,
    ) -> Result<Arc<Self>> {
        Self::start_with_publisher(path, directory, upper, Publisher::default())
    }

    pub fn start_with_publisher(
        path: PathBuf,
        directory: PathBuf,
        upper: Option<OverlayUpper>,
        publisher: Publisher,
    ) -> Result<Arc<Self>> {
        let task: Task = serde_json::from_slice(&fs::read(&path)?)?;
        task.validate()?;
        let ack = path.with_extension("ack.json");
        let state = if ack.exists() {
            let ack: Value = serde_json::from_slice(&fs::read(ack)?)?;
            ensure!(
                ack["request_id"] == task.request_id && ack["generation"] == task.generation,
                "stale memory task ACK"
            );
            ack
        } else {
            json!({"state":"saving"})
        };
        let this = Arc::new(Self {
            task,
            path,
            state: Mutex::new(state),
            changed: Condvar::new(),
            publisher,
        });
        if this.status()["state"] != "durable" {
            let worker = this.clone();
            std::thread::spawn(move || {
                let result = worker.run(&directory, upper);
                let value = match result {
                    Ok(value) => value,
                    Err(error) => json!({"state":"failed", "error":format!("{error:#}"),
                        "request_id":worker.task.request_id, "generation":worker.task.generation}),
                };
                *worker.state.lock().unwrap() = value;
                worker.changed.notify_all();
            });
        }
        Ok(this)
    }

    pub fn status(&self) -> Value {
        self.state.lock().unwrap().clone()
    }

    pub fn wait_status(&self, request_id: &str, timeout: Duration) -> Result<Value> {
        ensure!(request_id == self.task.request_id, "stale memory task");
        let (state, _) = self
            .changed
            .wait_timeout_while(self.state.lock().unwrap(), timeout, |value| {
                value["state"] == "saving"
            })
            .unwrap();
        let mut value = state.clone();
        value["request_id"] = self.task.request_id.clone().into();
        if value["state"] == "durable" {
            value["service_confirmed_ns"] = now().into();
        }
        Ok(value)
    }

    pub fn wait(&self) -> Result<()> {
        let mut state = self.state.lock().unwrap();
        while state["state"] == "saving" {
            state = self.changed.wait(state).unwrap();
        }
        ensure!(
            state["state"] == "durable",
            "memory dependency: {}",
            state["error"]
        );
        Ok(())
    }

    fn inject(&self, point: &str) -> Result<()> {
        if self.task.fault.as_deref() == Some(point) {
            let marker = self.path.with_extension(format!("{point}.fired"));
            if !marker.exists() {
                save(&marker, &json!({"point":point}))?;
                anyhow::bail!("injected {point}");
            }
        }
        Ok(())
    }

    fn run(&self, directory: &Path, upper: Option<OverlayUpper>) -> Result<Value> {
        if let Some(hold) = &self.task.hold {
            while hold.exists() {
                std::thread::sleep(Duration::from_millis(10));
            }
        }
        self.inject("after-memory")?;
        let task = &self.task;
        let epoch = directory.join(format!("epoch-{}", task.epoch));
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        let started = now();
        let recovered = upper.is_none();
        let mut copied = 0u64;
        let mut reused = 0u64;
        let preparation_start = Instant::now();
        let preload = execute(
            &self.publisher,
            &task.catalog,
            Request::Preload {
                base: task.base.clone(),
            },
        )?;
        let candidate = self.path.with_extension("candidate.json");
        let mut revision = if candidate.exists() {
            serde_json::from_slice::<Value>(&fs::read(&candidate)?)?["revision"]
                .as_u64()
                .context("candidate revision")?
        } else {
            0
        };
        let mut preparation_ns = preparation_start.elapsed().as_nanos() as u64;
        let mut prepared = Value::Null;
        let mut advance = |upper: &OverlayUpper| -> Result<()> {
            if upper.layout_revision() == revision {
                return Ok(());
            }
            let start = Instant::now();
            let chunks = upper
                .layout_since(revision)?
                .into_iter()
                .map(|c| incremental_dax::prepared::Chunk {
                    logical: c.logical,
                    revision: c.revision,
                    members: c.members,
                    runs: c
                        .runs
                        .into_iter()
                        .map(|r| incremental_dax::prepared::Run {
                            first: r.first,
                            pages: r.pages,
                            offset: r.offset,
                        })
                        .collect(),
                })
                .collect();
            let identity = upper.identity();
            prepared = execute(
                &self.publisher,
                &task.catalog,
                Request::Stage {
                    base: task.base.clone(),
                    upper: upper.path(),
                    identity: incremental_dax::prepared::Identity {
                        owner: identity.owner.to_string(),
                        epoch: identity.epoch,
                        device: identity.device,
                        inode: identity.inode,
                    },
                    from_revision: revision,
                    revision: upper.layout_revision(),
                    chunks,
                    record: candidate.clone(),
                },
            )?;
            revision = upper.layout_revision();
            preparation_ns += start.elapsed().as_nanos() as u64;
            Ok(())
        };
        let mut cache_ranges = Vec::new();
        let sealed = runtime.block_on(async {
            let state: Value = serde_json::from_slice(&fs::read(epoch.join("state.json"))?)?;
            if !state["seal_eof"].is_null() || epoch.join("seal-intent.json").exists() {
                drop(upper);
                let sealed = recover_seal(&epoch).await?;
                let terminal = OverlayUpper::open_terminal(&epoch, 256)?;
                advance(&terminal)?;
                if task.release_cache { cache_ranges = terminal.data_ranges(); }
                return Ok(sealed);
            }
            let pool = File::open(&task.pool)?;
            let metadata = pool.metadata()?;
            ensure!(
                metadata.dev() == task.pool_device
                    && metadata.ino() == task.pool_inode
                    && metadata.len() == task.length
                    && metadata.permissions().mode() & 0o222 == 0,
                "pool identity or sealed permissions changed"
            );
            let mut upper = match upper {
                Some(upper) => upper,
                None => OverlayUpper::reopen(&epoch, 256).await?,
            };
            ensure!(
                upper.identity().epoch == task.epoch && upper.length() == task.length,
                "memory task upper mismatch"
            );
            let existing: BTreeSet<_> = upper.delta().into_iter().map(|r| r.logical).collect();
            let mut batch = Vec::with_capacity(1024 * 1024);
            let mut first = 0;
            let mut next_prepare = 64 * 1024 * 1024;
            for logical in task.pages.iter() {
                if !recovered && existing.contains(&logical) && !task.dirty.contains(logical) {
                    reused += 4096;
                    continue;
                }
                if !batch.is_empty()
                    && (logical != first + batch.len() as u64 || batch.len() == 1024 * 1024)
                {
                    upper.write_pages_coalesced(first, &batch).await?;
                    copied += batch.len() as u64;
                    batch.clear();
                    self.inject("during-data")?;
                    if copied >= next_prepare {
                        advance(&upper)?;
                        next_prepare = copied + 64 * 1024 * 1024;
                    }
                }
                if batch.is_empty() {
                    first = logical;
                }
                let offset = batch.len();
                batch.resize(offset + 4096, 0);
                pool.read_exact_at(&mut batch[offset..], logical)?;
            }
            if !batch.is_empty() {
                upper.write_pages_coalesced(first, &batch).await?;
                copied += batch.len() as u64;
            }
            self.inject("during-data")?;
            ensure!(
                upper
                    .delta()
                    .iter()
                    .map(|r| r.logical)
                    .eq(task.pages.iter()),
                "saved members differ from frozen view"
            );
            let fence = upper.flush().await?;
            advance(&upper)?;
            if task.release_cache { cache_ranges = upper.data_ranges(); }
            upper.seal_compact(&fence).await
        })?;
        drop(advance);
        let data_ns = now();
        let publication_start = Instant::now();
        let identity = &sealed.fence.identity;
        let publication = execute(
            &self.publisher,
            &task.catalog,
            Request::PublishPrepared {
                descriptor: false,
                record: candidate,
                name: task.name.clone(),
                identity: incremental_dax::prepared::Identity {
                    owner: identity.owner.to_string(),
                    epoch: identity.epoch,
                    device: identity.device,
                    inode: identity.inode,
                },
                revision: sealed.layout_revision,
                generation: task.generation,
                output: task.output.clone(),
            },
        )?;
        self.inject("after-root")?;
        let mut ack = json!({"state":"durable", "request_id":task.request_id, "generation":task.generation,
            "epoch":task.epoch, "requested_ns":task.requested_ns, "started_ns":started,
            "data_ns":data_ns, "durable_ns":now(), "copied_bytes":copied, "reused_bytes":reused,
            "sequence":sealed.fence.sequence, "layout_revision":sealed.layout_revision,
            "path":sealed.path, "manifest":task.output, "recovered":recovered,
            "publication_ns":publication_start.elapsed().as_nanos() as u64,
            "preparation_ns":preparation_ns,"preload":preload,"prepared":prepared,
            "publication":publication});
        let ack_start = Instant::now();
        save(&self.path.with_extension("ack.json"), &ack)?;
        ack["ack_save_ns"] = (ack_start.elapsed().as_nanos() as u64).into();
        ack["ack_saved_ns"] = now().into();
        if task.release_cache {
            // Root and ACK are durable. Keep only the explicitly corresponding
            // payload offsets eligible; indices and all base sources stay hot.
            let start = Instant::now();
            let released = (|| -> Result<Value> {
                let pool = File::open(&task.pool)?;
                let meta = pool.metadata()?;
                ensure!(meta.dev() == task.pool_device && meta.ino() == task.pool_inode
                    && meta.len() == task.length && meta.permissions().mode() & 0o222 == 0,
                    "sealed pool no longer supplies this version");
                let file = File::open(&sealed.path)?;
                let file_length = file.metadata()?.len();
                let mut bytes = 0;
                for &(offset, length) in &cache_ranges {
                    ensure!(offset % 4096 == 0 && length % 4096 == 0
                        && offset.checked_add(length).is_some_and(|end| end <= file_length),
                        "invalid writeback payload range");
                    let error = unsafe { libc::posix_fadvise(file.as_raw_fd(), offset as i64,
                        length as i64, libc::POSIX_FADV_DONTNEED) };
                    ensure!(error == 0, "writeback cache advice failed: {error}");
                    bytes += length;
                }
                Ok(json!({"advised_bytes":bytes,"ranges":cache_ranges.len()}))
            })();
            ack["cache_release"] = match released {
                Ok(value) => value,
                Err(error) => json!({"error":format!("{error:#}")}),
            };
            ack["cache_release_ns"] = (start.elapsed().as_nanos() as u64).into();
        }
        self.inject("after-ack")?;
        Ok(ack)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use incremental_dax::{
        catalog::LayerCatalog,
        repository::ViewRepository,
        view::{Address, ViewIndex},
    };

    #[test]
    fn completion_wait_checks_identity_timeout_and_failure() -> Result<()> {
        let task: Task = serde_json::from_value(json!({
            "request_id":"wait-test", "generation":2, "epoch":1, "length":4096,
            "pool":"unused", "pool_device":0, "pool_inode":0, "pages":[], "dirty":[],
            "catalog":"unused", "base":"base", "name":"next", "storage_tool":"unused",
            "output":"unused", "requested_ns":0
        }))?;
        let worker = Arc::new(MemorySave {
            task,
            path: "unused".into(),
            state: Mutex::new(json!({"state":"saving"})),
            changed: Condvar::new(),
            publisher: Publisher::default(),
        });
        assert!(worker.wait_status("stale", Duration::ZERO).is_err());
        assert_eq!(
            worker.wait_status("wait-test", Duration::from_millis(1))?["state"],
            "saving"
        );
        let notified = worker.clone();
        let thread = std::thread::spawn(move || {
            notified
                .wait_status("wait-test", Duration::from_secs(10))
                .unwrap()
        });
        *worker.state.lock().unwrap() = json!({"state":"durable"});
        worker.changed.notify_all();
        let result = thread.join().unwrap();
        assert_eq!(result["state"], "durable");
        assert!(result["service_confirmed_ns"].as_u64().is_some());
        *worker.state.lock().unwrap() = json!({"state":"failed", "error":"injected"});
        assert_eq!(
            worker.wait_status("wait-test", Duration::ZERO)?["error"],
            "injected"
        );
        Ok(())
    }

    #[test]
    fn frozen_ranges_remain_compact_and_reject_overlap() -> Result<()> {
        let pages: PageRanges = serde_json::from_str("[[0,268435456]]")?;
        assert_eq!(pages.0.len(), 1);
        assert_eq!(pages.len(), 65536);
        assert_eq!(pages.iter().last(), Some(268435456 - 4096));
        pages.validate(1 << 30)?;
        let legacy: PageRanges = serde_json::from_str("[0,4096,[8192,8192]]")?;
        assert_eq!(legacy.0, vec![(0, 16384)]);
        for bad in ["[[0,8192],[4096,4096]]", "[[1,4096]]", "[[0,0]]"] {
            assert!(serde_json::from_str::<PageRanges>(bad).is_err());
        }
        assert!(pages.validate(4096).is_err());
        Ok(())
    }

    #[test]
    fn two_generations_reopen_and_retry_publication_boundaries() -> Result<()> {
        for fault in [
            None,
            Some("during-data"),
            Some("after-root"),
            Some("after-ack"),
        ] {
            let temp = tempfile::tempdir()?;
            let directory = temp.path();
            let catalog = LayerCatalog::new(directory.join("catalog"))?;
            let repo = ViewRepository::new(catalog.clone())?;
            let length = 512 * 4096;
            repo.save_view("base", &ViewIndex::chunked(length))?;
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?;
            let publisher = Publisher::default();
            execute(
                &publisher,
                catalog.root(),
                Request::Preload {
                    base: "base".into(),
                },
            )?;
            for epoch in 1..=2 {
                let pool = directory.join(format!("pool-{epoch}"));
                fs::write(&pool, vec![epoch as u8; length as usize])?;
                fs::set_permissions(&pool, fs::Permissions::from_mode(0o400))?;
                let meta = fs::metadata(&pool)?;
                let upper = runtime.block_on(OverlayUpper::create(
                    directory.join(format!("epoch-{epoch}")),
                    "test",
                    epoch,
                    length,
                    256,
                ))?;
                let task_path = directory.join(format!("task-{epoch}.json"));
                let task = Task {
                    request_id: format!("request-{epoch}"),
                    generation: epoch + 1,
                    epoch,
                    length,
                    pool,
                    pool_device: meta.dev(),
                    pool_inode: meta.ino(),
                    pages: (0..length).step_by(4096).collect(),
                    dirty: (0..length).step_by(4096).collect(),
                    membership_revision: length / 4096,
                    release_cache: true,
                    catalog: catalog.root().to_path_buf(),
                    base: if epoch == 1 {
                        "base".into()
                    } else {
                        "view1".into()
                    },
                    name: format!("view{epoch}"),
                    storage_tool: "unused".into(),
                    output: directory.join(format!("output-{epoch}.json")),
                    requested_ns: now(),
                    hold: None,
                    fault: if epoch == 1 {
                        fault.map(str::to_owned)
                    } else {
                        None
                    },
                };
                save(&task_path, &task)?;
                let worker = MemorySave::start_with_publisher(
                    task_path.clone(),
                    directory.into(),
                    Some(upper),
                    publisher.clone(),
                )?;
                if fault.is_some() && epoch == 1 {
                    assert!(worker.wait().is_err());
                    // A new publisher emulates process recovery; the request ID
                    // and durable candidate journal determine the same result.
                    let retry = MemorySave::start(task_path.clone(), directory.into(), None)?;
                    retry.wait()?;
                    assert_eq!(retry.status()["request_id"], task.request_id);
                } else {
                    worker.wait()?;
                    assert_eq!(worker.status()["preload"]["base_loads"], 0);
                }
                for generation in 1..=epoch {
                    let handle = repo.load_view(&format!("view{generation}"))?;
                    for extent in handle.view().lookup(0, length)? {
                        let Address::Layer { id, offset } = extent.address else {
                            panic!("missing saved source")
                        };
                        let layer = catalog.open_layer(id)?;
                        let mut bytes = vec![0; extent.length as usize];
                        File::open(&layer.record().path)?.read_exact_at(&mut bytes, offset)?;
                        assert_eq!(bytes, vec![generation as u8; extent.length as usize]);
                    }
                }
                execute(
                    &publisher,
                    catalog.root(),
                    Request::Preload {
                        base: format!("view{epoch}"),
                    },
                )?;
            }
        }
        Ok(())
    }
}
