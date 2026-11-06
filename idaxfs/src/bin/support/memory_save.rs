//! A recoverable pool-to-OverlayBD task, including root publication and ACK.
use anyhow::{ensure, Context, Result};
use incremental_dax::overlay_upper::{recover_seal, OverlayUpper};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::BTreeSet,
    fs::{self, File},
    io::Write,
    os::unix::fs::{FileExt, MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    process::Command,
    sync::{Arc, Condvar, Mutex},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

#[derive(Clone, Serialize, Deserialize)]
pub struct Task {
    pub request_id: String,
    pub generation: u64,
    pub epoch: u64,
    pub length: u64,
    pub pool: PathBuf,
    pub pool_device: u64,
    pub pool_inode: u64,
    #[serde(with = "page_runs")]
    pub pages: Vec<u64>,
    #[serde(with = "page_runs")]
    pub dirty: Vec<u64>,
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
        ensure!(
            self.pages.windows(2).all(|w| w[0] < w[1])
                && self.pages.iter().all(|p| p % 4096 == 0 && *p < self.length),
            "invalid memory members"
        );
        ensure!(
            self.dirty
                .iter()
                .all(|p| self.pages.binary_search(p).is_ok()),
            "dirty page outside memory view"
        );
        Ok(())
    }
}

// Logical membership is independent of the durable physical layout. Persist
// contiguous members as byte ranges; the worker expands them after resume.
mod page_runs {
    use serde::{Deserialize, Deserializer, Serialize, Serializer};
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Entry {
        Page(u64),
        Run((u64, u64)),
    }
    pub fn serialize<S: Serializer>(pages: &[u64], serializer: S) -> Result<S::Ok, S::Error> {
        let mut ranges: Vec<(u64, u64)> = Vec::new();
        for &page in pages {
            if let Some(last) = ranges.last_mut().filter(|r| r.0 + r.1 == page) {
                last.1 += 4096;
            } else {
                ranges.push((page, 4096));
            }
        }
        ranges.serialize(serializer)
    }
    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Vec<u64>, D::Error> {
        let entries = Vec::<Entry>::deserialize(deserializer)?;
        let mut pages = Vec::new();
        for entry in entries {
            let (start, length) = match entry {
                Entry::Page(p) => (p, 4096),
                Entry::Run(r) => r,
            };
            if start % 4096 != 0
                || length == 0
                || length % 4096 != 0
                || length > (1u64 << 40)
                || start.checked_add(length).is_none()
            {
                return Err(serde::de::Error::custom("invalid memory page run"));
            }
            pages.extend((start..start + length).step_by(4096));
        }
        Ok(pages)
    }
}

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos() as u64
}

pub fn save(path: &Path, value: &impl Serialize) -> Result<()> {
    let pending = path.with_extension("pending");
    let mut file = File::create(&pending)?;
    serde_json::to_writer(&mut file, value)?;
    file.write_all(b"\n")?;
    file.sync_all()?;
    fs::rename(pending, path)?;
    File::open(path.parent().context("missing task directory")?)?.sync_all()?;
    Ok(())
}

pub struct MemorySave {
    pub task: Task,
    pub path: PathBuf,
    state: Mutex<Value>,
    changed: Condvar,
}

impl MemorySave {
    pub fn start(
        path: PathBuf,
        directory: PathBuf,
        upper: Option<OverlayUpper>,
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
        let runtime = tokio::runtime::Runtime::new()?;
        let started = now();
        let recovered = upper.is_none();
        let mut copied = 0u64;
        let mut reused = 0u64;
        let sealed = runtime.block_on(async {
            let state: Value = serde_json::from_slice(&fs::read(epoch.join("state.json"))?)?;
            if !state["seal_eof"].is_null() || epoch.join("seal-intent.json").exists() {
                drop(upper);
                return recover_seal(&epoch).await;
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
            let dirty: BTreeSet<_> = task.dirty.iter().copied().collect();
            let mut batch = Vec::with_capacity(1024 * 1024);
            let mut first = 0;
            for logical in &task.pages {
                if !recovered && existing.contains(logical) && !dirty.contains(logical) {
                    reused += 4096;
                    continue;
                }
                if !batch.is_empty()
                    && (*logical != first + batch.len() as u64 || batch.len() == 1024 * 1024)
                {
                    upper.write_pages_coalesced(first, &batch).await?;
                    copied += batch.len() as u64;
                    batch.clear();
                    self.inject("during-data")?;
                }
                if batch.is_empty() {
                    first = *logical;
                }
                let offset = batch.len();
                batch.resize(offset + 4096, 0);
                pool.read_exact_at(&mut batch[offset..], *logical)?;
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
                    .eq(task.pages.iter().copied()),
                "saved members differ from frozen view"
            );
            let fence = upper.flush().await?;
            upper.seal(&fence, None).await
        })?;
        let data_ns = now();
        let changes = self.path.with_extension("changes.json");
        save(
            &changes,
            &sealed
                .pages
                .iter()
                .map(|p| json!([p.logical, p.offset]))
                .collect::<Vec<_>>(),
        )?;
        let output = Command::new(&task.storage_tool)
            .arg(&task.catalog)
            .arg(&task.base)
            .arg(&task.name)
            .arg(&sealed.path)
            .arg(&changes)
            .arg(task.generation.to_string())
            .arg(&task.output)
            .arg("--compact")
            .output()?;
        ensure!(
            output.status.success(),
            "root publication: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        self.inject("after-root")?;
        let ack = json!({"state":"durable", "request_id":task.request_id, "generation":task.generation,
            "epoch":task.epoch, "requested_ns":task.requested_ns, "started_ns":started,
            "data_ns":data_ns, "durable_ns":now(), "copied_bytes":copied, "reused_bytes":reused,
            "sequence":sealed.fence.sequence, "layout_revision":sealed.layout_revision,
            "path":sealed.path, "manifest":task.output, "recovered":recovered});
        save(&self.path.with_extension("ack.json"), &ack)?;
        self.inject("after-ack")?;
        Ok(ack)
    }
}
