//! Per-sandbox, in-process controller. All filesystem/VSOCK/SCM_RIGHTS work
//! stays on blocking workers; the Tokio side only owns dispatch and cancellation.
#[path = "broker_capture.rs"]
mod capture;
#[path = "broker_io.rs"]
mod io;
#[path = "static_upper.rs"]
pub(super) mod static_upper;
use anyhow::{bail, ensure, Context, Result};
use io::*;
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File, OpenOptions},
    os::{
        fd::{AsRawFd, OwnedFd, RawFd},
        unix::fs::MetadataExt,
    },
    path::{Path, PathBuf},
    process::Stdio,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    thread::JoinHandle,
    time::{Duration, Instant},
};
use tokio::{
    process::{Child, Command},
    runtime::Handle,
};

#[derive(Clone)]
pub(crate) struct StartConfig {
    pub work: PathBuf,
    pub image: PathBuf,
    pub global: PathBuf,
    pub native: PathBuf,
    pub cache: PathBuf,
    pub size: u64,
    pub restore: Option<PathBuf>,
}

fn ns(start: Instant) -> u64 {
    start.elapsed().as_nanos() as u64
}
fn add(value: &mut Value, key: &str, n: u64) {
    value[key] = json!(value[key].as_u64().unwrap_or(0) + n);
}
fn merge(value: &mut Value, other: Value) -> Result<()> {
    value
        .as_object_mut()
        .context("metrics object")?
        .extend(other.as_object().context("metrics reply")?.clone());
    Ok(())
}
fn accumulate(value: &mut Value, other: Value) -> Result<()> {
    for (key, n) in other.as_object().context("counter object")? {
        add(value, key, n.as_u64().context("counter")?);
    }
    Ok(())
}

fn run_native(handle: &Handle, native: &Path, args: &[&std::ffi::OsStr]) -> Result<Vec<u8>> {
    handle.block_on(async {
        let mut command = Command::new(native);
        command
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        let child = crate::privileges::spawn_tokio_command_scoped(command, &[], || Ok(())).await?;
        let output = tokio::time::timeout(Duration::from_secs(120), child.wait_with_output())
            .await
            .context("native command timeout")??;
        ensure!(
            output.status.success(),
            "native {args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        Ok(output.stdout)
    })
}
fn cached_base(config: &StartConfig, handle: &Handle) -> Result<PathBuf> {
    fs::create_dir_all(&config.cache)?;
    let lock = OpenOptions::new()
        .create(true)
        .append(true)
        .open(config.cache.join("cache.lock"))?;
    if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX) } < 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let image = read_json(&config.image)?;
    let mut paths = vec![config.image.clone()];
    for row in rows(&image, "lowers")? {
        paths.push(path(row, "file")?);
    }
    let files = paths
        .iter()
        .map(|p| {
            ensure!(
                p.is_absolute(),
                "base cache needs resolved local layer paths"
            );
            Ok(json!({"path":p,"identity":identity(p)?}))
        })
        .collect::<Result<Vec<_>>>()?;
    let key = json!({"files":files,"size":config.size});
    let catalog_path = config.cache.join("catalog.json");
    let mut catalog = if catalog_path.exists() {
        read_json(&catalog_path)?
    } else {
        json!([])
    };
    let entries = catalog.as_array_mut().context("base catalog")?;
    for row in entries.iter() {
        if row["key"] == key {
            let root = path(row, "root")?;
            ensure!(root.is_file(), "cached native root disappeared");
            return Ok(root);
        }
    }
    let destination = config.cache.join(format!("base-{}", uuid::Uuid::now_v7()));
    let size = config.size.to_string();
    let output = run_native(
        handle,
        &config.native,
        &[
            "materialize".as_ref(),
            config.global.as_os_str(),
            config.image.as_os_str(),
            destination.as_os_str(),
            size.as_ref(),
        ],
    )?;
    let mut result: Value = serde_json::from_slice(&output)?;
    let root = path(&result, "root")?;
    result["key"] = key;
    entries.push(result);
    atomic_json(&catalog_path, &catalog)?;
    Ok(root)
}

/// Joining is mandatory even when the guest operation has already failed.
#[derive(Default)]
struct Preparation(Option<JoinHandle<Result<Value>>>);
impl Preparation {
    fn finish(&mut self, detail: &mut Value) -> Result<()> {
        if let Some(worker) = self.0.take() {
            accumulate(
                detail,
                worker
                    .join()
                    .map_err(|_| anyhow::anyhow!("source preparation panicked"))??,
            )?;
        }
        Ok(())
    }
}
impl Drop for Preparation {
    fn drop(&mut self) {
        if let Some(worker) = self.0.take() {
            let _ = worker.join();
        }
    }
}

/// The guest block ioctl treats kind 2 as an unshared body slot. Its radix
/// entry stays valid, but faults fall back to the ordinary block device.
/// Never derive eligibility from the current slot number or a path alias.
#[derive(Clone, Copy)]
struct DaxScope {
    base: (u64, u64),
    incremental: bool,
}
impl DaxScope {
    fn new(root: &Value, saved: Option<&Value>, incremental: bool) -> Result<Self> {
        let st = path(&root["sources"][0], "path")?.metadata()?;
        let base = (st.dev(), st.ino());
        if let Some(saved) = saved {
            let previous = &saved["metrics"]["guest_root"];
            ensure!(
                previous["base_identity"] == json!(base)
                    && previous["incremental_dax"] == incremental
                    && previous["generation"] == root["generation"],
                "restored DAX scope or root generation differs from capture"
            );
        } else {
            ensure!(
                rows(root, "sources")?.iter().skip(1).all(Value::is_null),
                "initial DAX image must have one body source"
            );
        }
        Ok(Self { base, incremental })
    }

    fn body_kind(self, binding: &Value) -> Result<u64> {
        let identity = (number(binding, "device")?, number(binding, "inode")?);
        Ok(if self.incremental || self.base == identity { 0 } else { 2 })
    }
}

struct Broker {
    config: StartConfig,
    handle: Handle,
    native_dir: PathBuf,
    child: Option<Child>,
    ublk: Value,
    device_identity: Option<(u64, u64)>,
    guest: Option<GuestClient>,
    tx: Option<String>,
    bindings: Vec<Value>,
    binding_generations: BTreeMap<u64, u64>,
    dax_scope: Option<DaxScope>,
    last_root: PathBuf,
    saved: Option<Value>,
    captured: Option<Value>,
    terminal: bool,
}
impl Broker {
    fn start(config: StartConfig, handle: Handle) -> Result<Self> {
        let _timing = super::fork_timing::span(&config.work, "broker_process_start");
        // Existing P3 diagnostics inspect this file. Startup consumes the
        // in-memory config and does not poll or read this diagnostic copy.
        fs::write(
            config.work.join("idax-config.json"),
            serde_json::to_vec(&json!({
                "work":config.work,"image":config.image,"global":config.global,"size":config.size,
                "native":config.native,"cache":config.cache,"restore":config.restore
            }))?,
        )?;
        let mut broker = Self {
            native_dir: config.work.join("native"),
            config,
            handle,
            child: None,
            ublk: Value::Null,
            device_identity: None,
            guest: None,
            tx: None,
            bindings: Vec::new(),
            binding_generations: BTreeMap::new(),
            dax_scope: None,
            last_root: PathBuf::new(),
            saved: None,
            captured: None,
            terminal: false,
        };
        if let Some(metadata) = &broker.config.restore {
            let _timing = super::fork_timing::span(&broker.config.work, "broker_clone_bundle");
            let saved = clone_bundle(metadata, &broker.config.work.join("idax-restored"))?;
            broker.last_root = path(&saved, "root")?;
            broker.bindings = rows(&saved, "bindings")?.clone();
            if let Some(generations) = saved.get("binding_generations") {
                broker.binding_generations = serde_json::from_value(generations.clone())?;
            }
            for b in &broker.bindings {
                broker
                    .binding_generations
                    .insert(number(b, "index")?, number(b, "generation")?);
            }
            broker.saved = Some(saved);
        } else {
            broker.last_root = cached_base(&broker.config, &broker.handle)?;
        }
        if std::env::var_os("IDAX_INCREMENTAL_DAX").is_some() {
            let incremental = enabled("IDAX_INCREMENTAL_DAX", true)?;
            ensure!(
                enabled("IDAX_INCREMENTAL_SEAL", true)?
                    && (incremental || !enabled("IDAX_CAPTURE_HANDOFF", true)?),
                "base-only DAX requires shared seals and disabled handoff"
            );
            broker.dax_scope = Some(DaxScope::new(
                &read_json(&broker.last_root)?,
                broker.saved.as_ref(),
                incremental,
            )?);
        } else if !enabled("IDAX_INCREMENTAL_SEAL", true)? {
            let root = read_json(&broker.last_root)?;
            ensure!(rows(&root, "sources")?.iter().skip(1).all(Value::is_null),
                    "Static-DAX permits only base source slot 0");
        }
        let queues: u16 = std::env::var("IDAX_NATIVE_QUEUES")
            .unwrap_or_else(|_| "1".into())
            .parse()?;
        ensure!(
            (1..=16).contains(&queues),
            "IDAX_NATIVE_QUEUES must be 1..=16"
        );
        let fast_poll = enabled("IDAX_BROKER_READY_POLL", true)?;
        // B2 two-round medians and both C1-C3 variants passed; off retains
        // the separate-process path for same-binary regression comparisons.
        let combined = enabled("IDAX_NATIVE_COMBINED_START", true)?
            && broker.saved.as_ref().is_none_or(|s| s.get("private_upper").is_none());
        if !combined {
            let _timing = super::fork_timing::span(&broker.config.work, "broker_native_init");
            let size = broker.config.size.to_string();
            run_native(
                &broker.handle,
                &broker.config.native,
                &[
                    "native-init-hybrid".as_ref(),
                    broker.native_dir.as_os_str(),
                    size.as_ref(),
                    "--block-root".as_ref(),
                    broker.last_root.as_os_str(),
                ],
            )?;
            if let Some(upper) = broker.saved.as_ref().and_then(|s| s.get("private_upper")) {
                ensure!(!enabled("IDAX_INCREMENTAL_SEAL", true)?, "Static-DAX snapshot requires IDAX_INCREMENTAL_SEAL=off");
                let stats = static_upper::restore_upper(upper, &broker.native_dir)?;
                fs::write(broker.config.work.join("idax-upper-restore.json"), serde_json::to_vec(&stats)?)?;
            }
        }
        let serve_started = Instant::now();
        let mut command = Command::new(&broker.config.native);
        let ready = if combined {
            let (reader, writer) = ready_pipe()?;
            command
                .arg("native-serve-hybrid")
                .arg(&broker.native_dir)
                .arg(broker.config.size.to_string())
                .arg("--block-root")
                .arg(&broker.last_root)
                .arg(queues.to_string())
                .arg("--ready-fd")
                .arg("0")
                .stdin(Stdio::from(writer));
            Some(reader)
        } else {
            command
                .arg("native-serve")
                .arg(&broker.native_dir)
                .arg(queues.to_string())
                .stdin(Stdio::null());
            None
        };
        {
            let log = File::create(broker.config.work.join("native.log"))?;
            command.stdout(log.try_clone()?).stderr(log);
        }
        broker.child = Some(broker.handle.block_on(
            crate::privileges::spawn_tokio_command_scoped(command, &[], || Ok(())),
        )?);
        let mut init_ns = 0;
        if let Some(ready) = ready {
            broker.ublk = read_ready(ready, Duration::from_secs(30))?;
            init_ns = number(&broker.ublk, "native_init_ns")?;
            let mut timing = super::fork_timing::span(&broker.config.work, "broker_native_init");
            timing.set_extra(json!({"native_init_ns":init_ns,"combined":true}));
        } else {
            let deadline = Instant::now() + Duration::from_secs(30);
            let mut delay = if fast_poll { 1 } else { 20 };
            while !broker.native_dir.join("ublk.json").is_file() {
                if let Some(status) = broker.child.as_mut().unwrap().try_wait()? {
                    anyhow::bail!("native process exited ({status}): {}",
                        fs::read_to_string(broker.config.work.join("native.log"))
                            .unwrap_or_else(|error| format!("read native.log: {error}")));
                }
                ensure!(Instant::now() < deadline, "native ublk startup timeout");
                std::thread::sleep(Duration::from_millis(delay));
                if fast_poll {
                    delay = (delay * 2).min(8);
                }
            }
            broker.ublk = read_json(&broker.native_dir.join("ublk.json"))?;
        }
        let st = path(&broker.ublk, "device")?.metadata()?;
        broker.device_identity = Some((st.dev(), st.ino()));
        let mut timing = super::fork_timing::span(&broker.config.work, "broker_native_ready");
        timing.set_extra(
            json!({"native_ready_ns":ns(serve_started).saturating_sub(init_ns),"combined_total_ns":ns(serve_started),
                "queues":queues,"fast_poll":fast_poll,"combined":combined}),
        );
        Ok(broker)
    }
    fn device(&self, request: Value, fd: Option<RawFd>) -> Result<Value> {
        vmm_command(&self.config.work.join("idax.sock"), request, fd)
    }
    fn native(&self, op: &str, args: Value) -> Result<(Value, Vec<OwnedFd>)> {
        native_call(&self.native_dir.join("control.sock"), op, args)
    }
    fn guest(&mut self, op: &str, mut args: Value) -> Result<Value> {
        if let Some(tx) = &self.tx {
            args["tx"] = json!(tx);
        }
        self.guest
            .as_mut()
            .context("guest not connected")?
            .call(op, args)
    }
    fn bind(&mut self, fd: RawFd, path: PathBuf) -> Result<Value> {
        let mut st: libc::stat = unsafe { std::mem::zeroed() };
        if unsafe { libc::fstat(fd, &mut st) } < 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        for b in &self.bindings {
            if number(b, "device")? == st.st_dev && number(b, "inode")? == st.st_ino {
                ensure!(
                    number(b, "file_size")? == st.st_size as u64,
                    "immutable source changed size"
                );
                return Ok(b.clone());
            }
        }
        let used = self
            .bindings
            .iter()
            .map(|b| number(b, "index"))
            .collect::<Result<BTreeSet<_>>>()?;
        let index = (0..1024)
            .find(|n| !used.contains(n))
            .context("IDAX binding slots exhausted")?;
        let mut ordered = self
            .bindings
            .iter()
            .map(|b| Ok((number(b, "offset")?, number(b, "length")?)))
            .collect::<Result<Vec<_>>>()?;
        ordered.sort_unstable();
        let mut offset = 0u64;
        for (start, length) in ordered {
            if offset
                .checked_add(st.st_size as u64)
                .context("binding extent overflow")?
                <= start
            {
                break;
            }
            offset = offset.max(
                start
                    .checked_add(length)
                    .context("binding extent overflow")?,
            );
        }
        let generation = self
            .binding_generations
            .get(&index)
            .copied()
            .unwrap_or(0)
            .checked_add(1)
            .context("binding generation overflow")?;
        lease(fd)?;
        let mut binding = self.device(json!({"op":"bind","index":index,"generation":generation,"offset":offset,"length":st.st_size,"file_offset":0}),Some(fd))?;
        binding["path"] = json!(path);
        self.bindings.push(binding.clone());
        self.binding_generations.insert(index, generation);
        Ok(binding)
    }
    fn retire_bindings(&mut self) -> Result<Value> {
        let mut metrics = json!({"retired_bindings_released":0,"pinned_retired_bindings":[]});
        if !enabled("IDAX_RETIRED_BINDINGS", true)? {
            return Ok(metrics);
        }
        let root = read_json(&self.last_root)?;
        let mut active = BTreeSet::new();
        for kind in ["sources", "nodes"] {
            for row in rows(&root, kind)?.iter().filter(|r| !r.is_null()) {
                let st = path(row, "path")?.metadata()?;
                active.insert((st.dev(), st.ino()));
            }
        }
        let key = |b: &Value| -> Result<_> { Ok((number(b, "device")?, number(b, "inode")?)) };
        if self
            .bindings
            .iter()
            .all(|b| key(b).is_ok_and(|k| active.contains(&k)))
        {
            return Ok(metrics);
        }
        let states = self.device(json!({"op":"query","bindings_only":true}), None)?;
        let states = rows(&states, "bindings")?
            .iter()
            .filter(|b| !b.is_null())
            .map(|b| Ok((number(b, "index")?, b)))
            .collect::<Result<BTreeMap<_, _>>>()?;
        // Update after each successful release, so a later error cannot make a
        // released slot look live to cleanup or a diagnostic caller.
        let mut i = 0;
        while i < self.bindings.len() {
            let b = &mut self.bindings[i];
            let current = states
                .get(&number(b, "index")?)
                .context("missing VMM binding")?;
            ensure!(
                current["generation"] == b["generation"],
                "binding generation changed"
            );
            b["refs"] = current["refs"].clone();
            if active.contains(&key(b)?) {
                i += 1;
                continue;
            }
            if number(current, "refs")? != 0 {
                metrics["pinned_retired_bindings"].as_array_mut().unwrap().push(json!({"index":b["index"],"generation":b["generation"],"refs":b["refs"],"file_size":b["file_size"],"device":b["device"],"inode":b["inode"]}));
                i += 1;
                continue;
            }
            let request = json!({"op":"release","index":b["index"],"generation":b["generation"]});
            self.device(request, None)?;
            self.bindings.remove(i);
            add(&mut metrics, "retired_bindings_released", 1);
        }
        Ok(metrics)
    }
    fn root(&mut self) -> Result<Value> {
        let (mut sources, mut mutable) = (Vec::new(), Vec::new());
        let (mut cursor, mut mutable_cursor) = (0, 0);
        loop {
            let (value, files) = self.native(
                "block-root",
                json!({"cursor":cursor,"mutable_cursor":mutable_cursor}),
            )?;
            for source in rows(&value, "sources")? {
                let kind = if source["kind"] == "body" { 0 } else { 1 };
                let slot = number(source, "slot")? as usize;
                let path = path(
                    &value["root"][if kind == 0 { "sources" } else { "nodes" }][slot],
                    "path",
                )?;
                let fd = files
                    .get(number(source, "descriptor")? as usize)
                    .context("native source descriptor")?;
                let b = self.bind(fd.as_raw_fd(), path)?;
                // Keep the binding and lease on both systems so publication,
                // cloning, compaction and GC share the same ownership graph.
                if kind == 0 && self.dax_scope.map(|s| s.body_kind(&b)).transpose()? == Some(2) {
                    sources.push(json!({"kind":2,"slot":slot,"offset":0,"length":0,"binding":0,"generation":0}));
                    continue;
                }
                sources.push(json!({"kind":kind,"slot":slot,"offset":b["offset"],"length":b["length"],"binding":b["index"],"generation":b["generation"]}));
            }
            mutable.extend(rows(&value, "mutable")?.iter().cloned());
            drop(files);
            if value["complete"] == true && value["mutable_complete"] == true {
                self.last_root = path(&value, "path")?;
                return Ok(json!({"root":value["root"],"sources":sources,"mutable":mutable}));
            }
            let next = (number(&value, "cursor")?, number(&value, "mutable_cursor")?);
            ensure!(
                next != (cursor, mutable_cursor),
                "native root cursor stalled"
            );
            (cursor, mutable_cursor) = next;
        }
    }
    fn connect(&mut self, reconnect: bool) -> Result<()> {
        if self.guest.is_some() {
            return Ok(());
        }
        let mut timing = super::fork_timing::span(&self.config.work, "broker_vsock_connect");
        let policy = if reconnect {
            std::env::var("IDAX_VSOCK_RECONNECT").unwrap_or_else(|_| "fast".into())
        } else {
            "legacy".into()
        };
        ensure!(
            matches!(policy.as_str(), "legacy" | "fast"),
            "IDAX_VSOCK_RECONNECT must be legacy or fast"
        );
        let fast = policy == "fast";
        const FAST_ATTEMPT_MS: [u64; 8] = [15, 15, 20, 25, 35, 50, 100, 250];
        const FAST_DELAY_MS: [u64; 8] = [2, 2, 3, 4, 6, 10, 15, 20];
        let deadline = Instant::now() + Duration::from_secs(30);
        let mut attempts: usize = 0;
        let mut failures = Vec::new();
        loop {
            attempts += 1;
            let idx = (attempts - 1).min(FAST_ATTEMPT_MS.len() - 1);
            let started = Instant::now();
            let mut stage = "handshake";
            let budget = if fast {
                Duration::from_millis(FAST_ATTEMPT_MS[idx]).min(
                    deadline
                        .saturating_duration_since(Instant::now())
                        .max(Duration::from_millis(1)),
                )
            } else {
                Duration::from_secs(2)
            };
            let attempt_deadline = started + budget;
            let result = (|| -> Result<GuestClient> {
                let mut guest = GuestClient::connect(&self.config.work.join("idax.vsock"), budget)?;
                stage = "status";
                let status_budget = if fast {
                    attempt_deadline
                        .saturating_duration_since(Instant::now())
                        .max(Duration::from_millis(5))
                        .min(budget)
                } else {
                    Duration::from_secs(1)
                };
                guest.timeout(status_budget)?;
                guest.call("status", json!({}))?;
                guest.timeout(Duration::from_secs(30))?;
                Ok(guest)
            })();
            match result {
                Ok(guest) => {
                    self.guest = Some(guest);
                    timing.set_extra(
                        json!({"attempts":attempts,"policy":policy,"failures":failures}),
                    );
                    return Ok(());
                }
                Err(error) => {
                    failures.push(json!({"attempt":attempts,"stage":stage,"error":format!("{error:#}"),"elapsed_ns":ns(started)}));
                    timing.set_extra(
                        json!({"attempts":attempts,"policy":policy,"failures":failures}),
                    );
                    if Instant::now() >= deadline {
                        return Err(error);
                    }
                    std::thread::sleep(if fast {
                        Duration::from_millis(FAST_DELAY_MS[idx])
                            .min(deadline.saturating_duration_since(Instant::now()))
                    } else {
                        Duration::from_millis(50)
                    });
                }
            }
        }
    }
    fn fresh(&mut self) -> Result<Value> {
        self.connect(false)?;
        self.tx = Some(uuid::Uuid::now_v7().to_string());
        self.guest("freeze", json!({}))?;
        let root = self.root()?;
        self.guest("root", root)?;
        self.guest("thaw", json!({"consistent":true}))?;
        self.tx = None;
        Ok(json!({"ready":true,"published_file_records":0}))
    }
    fn prepare_restore(&mut self) -> Result<Value> {
        {
            let mut timing = super::fork_timing::span(&self.config.work, "child_bind_sources");
            timing.set_extra(json!({"sources":self.bindings.len()}));
            for binding in &self.bindings {
                let file = File::open(path(binding, "path")?)?;
                let st = file.metadata()?;
                ensure!(
                    (st.dev(), st.ino(), st.len())
                        == (
                            number(binding, "device")?,
                            number(binding, "inode")?,
                            number(binding, "file_size")?
                        ),
                    "restored source identity changed"
                );
                lease(file.as_raw_fd())?;
                let mut request = binding.clone();
                request["op"] = json!("bind");
                self.device(request, Some(file.as_raw_fd()))?;
            }
        }
        let mut timing = super::fork_timing::span(&self.config.work, "child_restore_windows");
        let budget: u64 = std::env::var("IDAX_RESTORE_PREFAULT_BYTES")
            .unwrap_or_else(|_| "131072".into())
            .parse()?;
        let result = self.device(
            json!({"op":"restore-ready","prefault_budget_bytes":budget}),
            None,
        )?;
        timing.set_extra(result.clone());
        Ok(result)
    }
    fn thaw(&mut self) -> Result<Value> {
        self.guest = None;
        self.connect(true)?;
        let tx = self.tx.clone().or_else(|| {
            self.saved
                .as_ref()
                .and_then(|s| s["tx"].as_str().map(str::to_owned))
        });
        let deadline = Instant::now() + Duration::from_secs(30);
        let status = loop {
            match self.guest("status", json!({})) {
                Ok(status) => break status,
                Err(error) => {
                    // Retry ONLY read-only status on transport reset. Protocol
                    // errors and both mutating operations below are terminal.
                    if error.downcast_ref::<std::io::Error>().is_none()
                        || Instant::now() >= deadline
                    {
                        return Err(error);
                    }
                    self.guest = None;
                    self.connect(true)?;
                }
            }
        };
        if self.dax_scope.is_some() {
            // Disconnecting the capture VSOCK invalidates the old session.
            // Only restore-transaction may revalidate that frozen tx/root.
            ensure!(status["frozen"] == true && status["valid"].is_boolean()
                && tx.is_some() && status["tx"] == json!(tx), "guest lost frozen DAX transaction");
        }
        if status["frozen"] == true {
            self.tx = tx.clone();
            let generation = read_json(&self.last_root)?["generation"].clone();
            let ack = self.guest(
                "restore-transaction",
                json!({"tx":tx,"root_generation":generation}),
            )?;
            let thawed = self.guest("thaw", json!({"tx":tx,"consistent":true}))?;
            if self.dax_scope.is_some() {
                ensure!(status["root_generation"] == generation
                    && ack["ok"] == true && ack["tx"] == status["tx"] && ack["frozen"] == true
                    && thawed["ok"] == true && thawed["frozen"] == false,
                    "guest did not acknowledge DAX root");
                fs::write(
                    self.config.work.join("idax-root-ack.json"),
                    serde_json::to_vec(&json!({"status":status,"restore":ack,"thaw":thawed}))?,
                )?;
            }
        }
        self.tx = None;
        let mut result = self.retire_bindings()?;
        result["ready"] = json!(true);
        result["live_bindings"] = json!(self.bindings);
        Ok(result)
    }
    fn fault(&self, point: &str) -> Result<()> {
        let marker = self.config.work.join("idax-fault");
        ensure!(
            !marker.is_file() || fs::read_to_string(marker)? != point,
            "injected capture failure: {point}"
        );
        Ok(())
    }
    fn invalidate(&mut self) {
        let already_terminal = self.terminal;
        self.terminal = true;
        if !already_terminal && self.tx.is_some() {
            let _ = self.guest("invalidate", json!({}));
        }
    }
    fn dispatch(&mut self, request: Value) -> Result<Value> {
        let result = (|| {
            let op = request["op"].as_str().context("broker operation")?;
            ensure!(!self.terminal || op == "stop", "terminal capture state");
            match op {
                "fresh" => self.fresh(),
                "restore-ready" => self.prepare_restore(),
                "thaw" => self.thaw(),
                "capture" => self.capture(&path(&request, "destination")?),
                "metrics" => Ok(self.native("metrics", json!({}))?.0),
                "probe-mmap" => {
                    self.connect(false)?;
                    self.guest("mmap", json!({"path":request["path"]}))
                }
                "verify-reuse" => {
                    self.connect(false)?;
                    self.guest("verify-reuse", json!({}))
                }
                "stop" => {
                    self.close()?;
                    Ok(json!({"stopped":true}))
                }
                _ => bail!("unsupported broker operation"),
            }
        })();
        if result.is_err() && self.tx.is_some() {
            self.invalidate();
        }
        result
    }
    fn close(&mut self) -> Result<()> {
        self.guest = None;
        let Some(mut child) = self.child.take() else {
            return Ok(());
        };
        let status = child.try_wait()?;
        let mut forced = status.is_some_and(|s| !s.success());
        if status.is_none() {
            let shutdown = native_call_timeout(
                &self.native_dir.join("control.sock"),
                "shutdown",
                json!({}),
                Duration::from_secs(5),
            );
            let clean = shutdown.is_ok()
                && matches!(self.handle.block_on(async {
                tokio::time::timeout(Duration::from_secs(5), child.wait()).await
            }), Ok(Ok(status)) if status.success());
            if !clean {
                child.start_kill()?;
                self.handle.block_on(child.wait())?;
                forced = true;
            }
        }
        // Do not remove a reused numeric ublk id after a clean shutdown.
        if forced {
            if let (Some(expected), Ok(device)) = (self.device_identity, path(&self.ublk, "device"))
            {
                if device
                    .metadata()
                    .is_ok_and(|st| (st.dev(), st.ino()) == expected)
                {
                    let id = number(&self.ublk, "id")?.to_string();
                    run_native(
                        &self.handle,
                        &self.config.native,
                        &["native-remove".as_ref(), id.as_ref()],
                    )?;
                }
            }
        }
        Ok(())
    }
}
impl Drop for Broker {
    fn drop(&mut self) {
        if let Err(error) = self.close() {
            eprintln!("IDAX broker cleanup: {error:#}");
        }
    }
}

#[derive(Clone)]
struct Service {
    broker: Arc<Mutex<Broker>>,
    gc: Arc<super::native_gc::Registration>,
    refresh: fn(&Path) -> Result<()>,
}
impl Service {
    async fn failed_reply(&self, error: String) -> Result<Value> {
        let service = self.clone();
        tokio::task::spawn_blocking(move || {
            let _transaction = service.gc.hold();
            let mut broker = service
                .broker
                .lock()
                .map_err(|_| anyhow::anyhow!("broker lock poisoned"))?;
            if broker.tx.is_some() {
                broker.invalidate();
            }
            Ok(json!({"error":error,"terminal":broker.terminal}))
        })
        .await?
    }
    async fn call(&self, request: Value) -> Result<Value> {
        // spawn_blocking is not cancellable. Keep GC ownership INSIDE the
        // worker and invalidate a transaction if its async caller disappears.
        struct Cancel(Arc<AtomicBool>, bool, Service, Handle);
        impl Drop for Cancel {
            fn drop(&mut self) {
                if self.1 {
                    self.0.store(true, Ordering::Release);
                    // Also cover cancellation after the worker completed but
                    // before its result was delivered to the async caller.
                    let service = self.2.clone();
                    self.3.spawn_blocking(move || {
                        let _transaction = service.gc.hold();
                        if let Ok(mut broker) = service.broker.lock() {
                            broker.invalidate();
                        }
                    });
                }
            }
        }
        let mut cancel = Cancel(
            Arc::new(AtomicBool::new(false)),
            true,
            self.clone(),
            Handle::current(),
        );
        let cancelled = cancel.0.clone();
        let service = self.clone();
        let result = tokio::task::spawn_blocking(move || -> Result<Value> {
            let _transaction = service.gc.hold();
            let mut broker = service
                .broker
                .lock()
                .map_err(|_| anyhow::anyhow!("broker lock poisoned"))?;
            if cancelled.load(Ordering::Acquire) {
                broker.invalidate();
                bail!("broker call cancelled");
            }
            let result = (|| -> Result<Value> {
                let result = broker.dispatch(request)?;
                if let Some(bindings) = result.get("live_bindings") {
                    service.gc.bindings(bindings)?;
                    (service.refresh)(&broker.config.work)?;
                }
                Ok(result)
            })();
            if cancelled.load(Ordering::Acquire) {
                broker.invalidate();
                bail!("broker call cancelled");
            }
            if result.is_err() && broker.tx.is_some() {
                broker.invalidate();
            }
            result
        })
        .await
        .context("broker worker failed")?;
        cancel.1 = false;
        result
    }
}

pub(crate) struct RustRuntime {
    pub device: PathBuf,
    service: Service,
    listener: Option<tokio::task::JoinHandle<()>>,
    socket: PathBuf,
    handle: Handle,
    stopping: bool,
    stopped: bool,
}
impl RustRuntime {
    pub(crate) async fn start(
        config: StartConfig,
        gc: Arc<super::native_gc::Registration>,
        refresh: fn(&Path) -> Result<()>,
    ) -> Result<Self> {
        let handle = Handle::current();
        let worker_handle = handle.clone();
        let socket = config.work.join("idax-broker.sock");
        let ready_gc = gc.clone();
        let broker = tokio::task::spawn_blocking(move || {
            let broker = Broker::start(config, worker_handle)?;
            ready_gc.ready()?;
            Ok::<_, anyhow::Error>(broker)
        })
        .await??;
        let device = path(&broker.ublk, "device")?;
        let mut runtime = Self {
            device,
            service: Service {
                broker: Arc::new(Mutex::new(broker)),
                gc,
                refresh,
            },
            listener: None,
            socket,
            handle,
            stopping: false,
            stopped: false,
        };
        runtime.listen()?;
        Ok(runtime)
    }
    fn listen(&mut self) -> Result<()> {
        let listener = tokio::net::UnixListener::bind(&self.socket)?;
        let service = self.service.clone();
        let socket = self.socket.clone();
        self.listener = Some(tokio::spawn(async move {
            use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
            // Serial, bounded diagnostics; ordinary runtime calls bypass UDS.
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    break;
                };
                let client = service.clone();
                let result = tokio::time::timeout(Duration::from_secs(120), async move {
                    let service = client;
                    let mut reader = BufReader::new(stream);
                    let request = async {
                        let mut line = Vec::new();
                        (&mut reader)
                            .take((1 << 20) + 1)
                            .read_until(b'\n', &mut line)
                            .await?;
                        ensure!(
                            line.len() <= 1 << 20 && line.last() == Some(&b'\n'),
                            "broker request bound"
                        );
                        Ok::<Value, anyhow::Error>(serde_json::from_slice(&line)?)
                    }
                    .await;
                    let stop = request.as_ref().is_ok_and(|r| r["op"] == "stop");
                    let result = match request {
                        Ok(request) => service.call(request).await,
                        Err(error) => Err(error),
                    };
                    let result = match result {
                        Ok(value) => value,
                        Err(error) => service.failed_reply(format!("{error:#}")).await?,
                    };
                    let mut bytes = serde_json::to_vec(&result)?;
                    bytes.push(b'\n');
                    if let Err(error) = reader.get_mut().write_all(&bytes).await {
                        tokio::task::spawn_blocking(move || {
                            let _transaction = service.gc.hold();
                            if let Ok(mut broker) = service.broker.lock() {
                                if broker.tx.is_some() {
                                    broker.invalidate();
                                }
                            }
                        });
                        return Err(error.into());
                    }
                    Ok::<_, anyhow::Error>(stop)
                })
                .await;
                if matches!(result, Ok(Ok(true))) {
                    break;
                }
                if result.is_err() {
                    let _ = service
                        .failed_reply("diagnostic controller timeout".into())
                        .await;
                }
            }
            let _ = tokio::fs::remove_file(socket).await;
        }));
        Ok(())
    }
    pub(crate) async fn call(&self, request: Value) -> Result<Value> {
        self.service.call(request).await
    }
    pub(crate) async fn stop(&mut self) -> Result<()> {
        if !self.stopping {
            self.service.gc.quiesce();
            self.stopping = true;
        }
        if let Some(listener) = self.listener.take() {
            listener.abort();
            let _ = listener.await;
        }
        let result = self.call(json!({"op":"stop"})).await.map(|_| ());
        let _ = tokio::fs::remove_file(&self.socket).await;
        self.stopped = result.is_ok();
        result
    }
}
impl Drop for RustRuntime {
    fn drop(&mut self) {
        if !self.stopping {
            self.service.gc.quiesce();
        }
        if self.stopped {
            return;
        }
        if let Some(listener) = self.listener.take() {
            listener.abort();
        }
        let service = self.service.clone();
        let socket = self.socket.clone();
        self.handle.spawn_blocking(move || {
            let _transaction = service.gc.hold();
            if let Ok(mut broker) = service.broker.lock() {
                if let Err(error) = broker.close() {
                    eprintln!("IDAX broker cleanup: {error:#}");
                }
            }
            let _ = fs::remove_file(socket);
        });
    }
}

#[cfg(test)]
#[path = "broker_tests.rs"]
mod tests;
