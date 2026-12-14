//! Internal native runtime. SandboxBackend and the external HTTP/CLI stay intact.
use super::broker::static_upper;
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs::File,
    io::Write,
    os::fd::AsRawFd,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    process::Stdio,
    sync::{Arc, Mutex, OnceLock},
};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    net::UnixStream,
    process::{Child, Command},
    time::{sleep, timeout, Duration, Instant},
};

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Config {
    #[serde(default)]
    pub broker: PathBuf,
    pub native: PathBuf,
    pub cache: PathBuf,
    pub require_kvm_source: bool,
}
impl Config {
    pub fn from_app(config: &crate::cfg::AppConfig) -> Result<Option<Self>> {
        match config.firecracker.storage_mode.as_str() {
            "overlaybd" => Ok(None),
            "idax" => {
                ensure!(
                    !config.pool.firecracker.enabled && !config.pool.block.enabled,
                    "M1 IDAX requires both pools disabled"
                );
                ensure!(
                    !config
                        .firecracker
                        .boot_args
                        .as_deref()
                        .unwrap_or("")
                        .contains("damon_reclaim.enabled=Y"),
                    "M1 requires DAMON disabled"
                );
                Ok(Some(Self {
                    broker: match broker_impl()? {
                        "python" => config
                            .firecracker
                            .idax_broker
                            .clone()
                            .context("idax_broker required for python broker")?,
                        _ => config.firecracker.idax_broker.clone().unwrap_or_default(),
                    },
                    native: config
                        .firecracker
                        .idax_native
                        .clone()
                        .context("idax_native required")?,
                    cache: config
                        .firecracker
                        .idax_cache
                        .clone()
                        .context("idax_cache required")?,
                    require_kvm_source: config.firecracker.idax_require_kvm_source,
                }))
            }
            _ => anyhow::bail!("unknown firecracker.storage_mode"),
        }
    }
}

pub struct Runtime {
    pub device: PathBuf,
    pub size: u64,
    backend: Backend,
}
enum Backend {
    Rust(super::broker::RustRuntime),
    Python(PythonRuntime),
}
fn broker_impl() -> Result<&'static str> {
    match std::env::var("IDAX_BROKER_IMPL").as_deref() {
        Ok("rust") | Err(std::env::VarError::NotPresent) => Ok("rust"),
        Ok("python") => Ok("python"),
        _ => anyhow::bail!("IDAX_BROKER_IMPL must be rust or python"),
    }
}
impl Runtime {
    pub async fn start(
        config: &Config,
        work: &Path,
        image: &Path,
        global: &Path,
        size: Option<u64>,
        restore: Option<&Path>,
    ) -> Result<Self> {
        if broker_impl()? == "python" {
            let runtime = PythonRuntime::start(config, work, image, global, size, restore).await?;
            return Ok(Self {
                device: runtime.device.clone(),
                size: runtime.size,
                backend: Backend::Python(runtime),
            });
        }
        let bytes = match size {
            Some(size) => size,
            None => {
                let mut command = Command::new(&config.native);
                command
                    .arg("size")
                    .arg(global)
                    .arg(image)
                    .stdout(Stdio::piped())
                    .stderr(Stdio::piped());
                let child =
                    crate::privileges::spawn_tokio_command_scoped(command, &[], || Ok(())).await?;
                let output = timeout(Duration::from_secs(120), child.wait_with_output())
                    .await
                    .context("native size timeout")??;
                ensure!(
                    output.status.success(),
                    "native image size: {}",
                    String::from_utf8_lossy(&output.stderr)
                );
                std::str::from_utf8(&output.stdout)?.trim().parse()?
            }
        };
        let gc_work = work.to_owned();
        let gc = tokio::task::spawn_blocking(move || {
            super::native_gc::Registration::new(&gc_work).map(Arc::new)
        })
        .await??;
        let runtime = super::broker::RustRuntime::start(
            super::broker::StartConfig {
                work: work.to_owned(),
                image: image.to_owned(),
                global: global.to_owned(),
                native: config.native.clone(),
                cache: config.cache.clone(),
                size: bytes,
                restore: restore.map(Path::to_owned),
            },
            gc,
            refresh_native,
        )
        .await?;
        Ok(Self {
            device: runtime.device.clone(),
            size: bytes,
            backend: Backend::Rust(runtime),
        })
    }
    pub async fn call(&self, request: Value) -> Result<Value> {
        match &self.backend {
            Backend::Rust(runtime) => timeout(Duration::from_secs(120), runtime.call(request))
                .await
                .context("IDAX controller timeout; capture must be invalidated")?,
            Backend::Python(runtime) => runtime.call(request).await,
        }
    }
    pub async fn stop(self) -> Result<()> {
        match self.backend {
            Backend::Rust(mut runtime) => runtime.stop().await,
            Backend::Python(runtime) => runtime.stop().await,
        }
    }
}

struct PythonRuntime {
    pub device: PathBuf,
    pub size: u64,
    work: PathBuf,
    child: Child,
    gc: super::native_gc::Registration,
}
impl PythonRuntime {
    pub async fn start(
        config: &Config,
        work: &Path,
        image: &Path,
        global: &Path,
        size: Option<u64>,
        restore: Option<&Path>,
    ) -> Result<Self> {
        let bytes = match size {
            Some(n) => n,
            None => {
                let output = Command::new(&config.native)
                    .arg("size")
                    .arg(global)
                    .arg(image)
                    .output()
                    .await?;
                ensure!(
                    output.status.success(),
                    "native image size: {}",
                    String::from_utf8_lossy(&output.stderr)
                );
                std::str::from_utf8(&output.stdout)?.trim().parse()?
            }
        };
        let path = work.join("idax-config.json");
        tokio::fs::write(
            &path,
            serde_json::to_vec(
                &json!({"work":work,"image":image,"global":global,"size":bytes,
            "native":config.native,"cache":config.cache,"restore":restore}),
            )?,
        )
        .await?;
        let log = std::fs::File::create(work.join("idax-broker.log"))?;
        let mut command = Command::new("python3");
        command
            .arg(&config.broker)
            .arg(&path)
            .stdin(Stdio::null())
            .stdout(log.try_clone()?)
            .stderr(log);
        let gc = super::native_gc::Registration::new(work)?;
        let _process_start = super::fork_timing::span(work, "broker_process_start");
        let child = crate::privileges::spawn_tokio_command_scoped(command, &[], || Ok(())).await?;
        let mut runtime = Self {
            device: PathBuf::new(),
            size: bytes,
            work: work.to_owned(),
            child,
            gc,
        };
        let deadline = Instant::now() + Duration::from_secs(120);
        let fast_poll = match std::env::var("IDAX_BROKER_READY_POLL").as_deref() {
            Ok("on") | Err(_) => true,
            Ok("off") => false,
            _ => anyhow::bail!("IDAX_BROKER_READY_POLL must be on or off"),
        };
        let mut poll_ms = if fast_poll { 1 } else { 20 };
        loop {
            if let Some(status) = runtime.child.try_wait()? {
                anyhow::bail!(
                    "IDAX broker exited {status}; see {}",
                    work.join("idax-broker.log").display()
                );
            }
            if let Ok(bytes) = tokio::fs::read(work.join("idax-ready.json")).await {
                let ready: Value = serde_json::from_slice(&bytes)?;
                runtime.device = PathBuf::from(ready["device"].as_str().context("native device")?);
                runtime.gc.ready()?;
                return Ok(runtime);
            }
            ensure!(Instant::now() < deadline, "native broker startup timeout");
            sleep(Duration::from_millis(poll_ms)).await;
            if fast_poll {
                poll_ms = (poll_ms * 2).min(8);
            }
        }
    }
    pub async fn call(&self, request: Value) -> Result<Value> {
        let _transaction = self.gc.hold();
        timeout(Duration::from_secs(120), async {
            let mut stream = UnixStream::connect(self.work.join("idax-broker.sock")).await?;
            let mut data = serde_json::to_vec(&request)?;
            data.push(b'\n');
            stream.write_all(&data).await?;
            let mut line = String::new();
            BufReader::new(stream).read_line(&mut line).await?;
            let result: Value = serde_json::from_str(&line)?;
            ensure!(result.get("error").is_none(), "IDAX controller: {result}");
            if let Some(bindings) = result.get("live_bindings") {
                self.gc.bindings(bindings)?;
                refresh_native(&self.work)?;
            }
            Ok(result)
        })
        .await
        .context("IDAX controller timeout; capture must be invalidated")?
    }
    pub async fn stop(mut self) -> Result<()> {
        let result = self.call(json!({"op":"stop"})).await;
        if result.is_err() {
            if let Some(pid) = self.child.id() {
                unsafe {
                    libc::kill(pid as i32, libc::SIGTERM);
                }
            }
        }
        timeout(Duration::from_secs(10), self.child.wait())
            .await
            .context("IDAX cleanup timeout")??;
        result.map(|_| ())
    }
}
impl Drop for PythonRuntime {
    fn drop(&mut self) {
        if let Some(pid) = self.child.id() {
            unsafe {
                libc::kill(pid as i32, libc::SIGTERM);
            }
        }
    }
}

fn read_json(path: &Path) -> Result<Value> {
    serde_json::from_slice(
        &std::fs::read(path).with_context(|| format!("read IDAX metadata {}", path.display()))?,
    )
    .context("IDAX metadata JSON")
}
fn json_path(value: &Value, key: &str) -> Result<PathBuf> {
    let path = PathBuf::from(value[key].as_str().with_context(|| format!("IDAX {key}"))?);
    ensure!(
        path.is_absolute(),
        "IDAX metadata requires absolute local paths"
    );
    Ok(path)
}
fn source_file(row: &Value) -> Result<File> {
    let path = json_path(row, "path")?;
    let file = File::open(&path)?;
    let st = file.metadata()?;
    ensure!(
        st.is_file() && st.permissions().mode() & 0o222 == 0,
        "IDAX source must be immutable: {}",
        path.display()
    );
    let size = row["file_size"]
        .as_u64()
        .or_else(|| row["bytes"].as_u64())
        .context("IDAX source size")?;
    ensure!(
        st.len() == size,
        "IDAX source size mismatch: {}",
        path.display()
    );
    if let Some(dev) = row["device"].as_u64() {
        ensure!(
            st.dev() == dev && Some(st.ino()) == row["inode"].as_u64(),
            "IDAX source inode changed: {}",
            path.display()
        );
    }
    lease(&file)?;
    Ok(file)
}

fn lease(file: &File) -> Result<()> {
    ensure!(
        unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_SH | libc::LOCK_NB) } == 0,
        "native source lease: {}",
        std::io::Error::last_os_error()
    );
    Ok(())
}

fn root_files(root: &Path) -> Result<Vec<File>> {
    let value = read_json(root)?;
    let mut files = vec![File::open(root)?];
    lease(&files[0])?;
    ensure!(value["version"] == 1, "unsupported native radix format");
    for kind in ["sources", "nodes"] {
        for row in value[kind]
            .as_array()
            .context("native root sources/nodes")?
            .iter()
            .filter(|r| !r.is_null())
        {
            files.push(source_file(row)?);
        }
    }
    Ok(files)
}

/// Validate every body/index and every older source still referenced by an IDAX
/// device token. This is inode/length validation, with no content-hash gate.
pub(crate) fn validate_bundle(metadata: &Path) -> Result<PathBuf> {
    let value = read_json(metadata)?;
    ensure!(value["version"] == 1, "unsupported IDAX snapshot format");
    let _root = root_files(&json_path(&value, "root")?)?;
    for row in value["bindings"].as_array().context("IDAX bindings")? {
        source_file(row)?;
    }
    let image = json_path(&value, "image")?;
    if let Some(upper) = value.get("private_upper") {
        ensure!(read_json(&image)?["upper"] == *upper, "private upper/image mismatch");
        for key in ["data", "index"] {
            let st = json_path(upper, key)?.metadata()?;
            ensure!(st.is_file() && st.permissions().mode() & 0o222 == 0, "snapshot private upper must be read-only");
        }
    }
    ensure!(
        json_path(&read_json(&image)?, "nativeIndex")? == json_path(&value, "root")?,
        "IDAX image/root mismatch"
    );
    Ok(image)
}

fn durable_json(path: &Path, value: &Value) -> Result<()> {
    let pending = path.with_extension("pending");
    let mut file = File::create(&pending)?;
    file.write_all(&serde_json::to_vec(value)?)?;
    file.sync_all()?;
    std::fs::rename(pending, path)?;
    File::open(path.parent().context("JSON parent")?)?.sync_all()?;
    Ok(())
}

/// Repository publication must preserve every immutable inode. EXDEV is fatal;
/// neither the native body nor radix nodes use the old copy fallback.
pub(crate) fn publish_bundle(metadata: &Path, destination: &Path) -> Result<PathBuf> {
    validate_bundle(metadata)?;
    let mut value = read_json(metadata)?;
    let mut root = read_json(&json_path(&value, "root")?)?;
    std::fs::create_dir_all(destination)?;
    let destination = std::fs::canonicalize(destination)?;
    let mut links = BTreeMap::new();
    for row in value["bindings"].as_array_mut().context("IDAX bindings")? {
        let source = json_path(row, "path")?;
        let file = source_file(row)?;
        let st = file.metadata()?;
        let target = destination.join(format!("source-{}-{}", st.dev(), st.ino()));
        if target.exists() {
            let existing = target.metadata()?;
            ensure!(
                existing.dev() == st.dev() && existing.ino() == st.ino(),
                "IDAX destination identity collision"
            );
        } else {
            std::fs::hard_link(&source, &target).with_context(|| {
                format!(
                    "IDAX requires same-filesystem hardlink: {} -> {}",
                    source.display(),
                    target.display()
                )
            })?;
        }
        row["path"] = json!(target);
        links.insert(source, target);
    }
    for kind in ["sources", "nodes"] {
        for row in root[kind]
            .as_array_mut()
            .context("native sources/nodes")?
            .iter_mut()
            .filter(|r| !r.is_null())
        {
            row["path"] = json!(links
                .get(&json_path(row, "path")?)
                .context("unbound native source")?);
        }
    }
    let root_path = destination.join("root.json");
    let image = destination.join("image.json");
    let output = destination.join("idax.json");
    value["root"] = json!(root_path);
    value["image"] = json!(image);
    let upper = if let Some(upper) = value.get("private_upper") {
        let copied = static_upper::copy_upper(upper, &destination)?;
        value["private_upper"] = copied.clone();
        copied
    } else { json!({}) };
    durable_json(&root_path, &root)?;
    durable_json(
        &image,
        &json!({"lowers":[],"upper":upper,"nativeIndex":root_path,"idaxMetadata":output}),
    )?;
    durable_json(&output, &value)?;
    validate_bundle(&output)?;
    Ok(output)
}

struct NativeLease {
    configs: Vec<PathBuf>,
    _files: Vec<File>,
}
type NativeLeases = BTreeMap<String, NativeLease>;
static NATIVE_LEASES: OnceLock<Mutex<NativeLeases>> = OnceLock::new();

/// RuntimeArtifactSet reaches native roots through its image configs. Keep all
/// body/index FDs plus older bindings alive for the same owner as the RAM lease.
fn lease_files(configs: &[PathBuf]) -> Result<Vec<File>> {
    let mut files = Vec::new();
    for path in configs {
        let image = read_json(path)?;
        if image.get("nativeIndex").is_some() {
            files.extend(root_files(&json_path(&image, "nativeIndex")?)?);
            if image.get("idaxMetadata").is_some() {
                let metadata = json_path(&image, "idaxMetadata")?;
                validate_bundle(&metadata)?;
                let bundle = read_json(&metadata)?;
                let file = File::open(metadata)?;
                lease(&file)?;
                files.push(file);
                for row in bundle["bindings"].as_array().context("IDAX bindings")? {
                    files.push(source_file(row)?);
                }
                if let Some(upper) = bundle.get("private_upper") {
                    for key in ["data", "index"] {
                        let file = File::open(json_path(upper, key)?)?;
                        lease(&file)?;
                        files.push(file);
                    }
                }
            }
        }
    }
    Ok(files)
}

pub(crate) fn pin_native(owner: &str, configs: &[PathBuf]) -> Result<()> {
    let files = lease_files(configs)?;
    let mut leases = NATIVE_LEASES.get_or_init(Default::default).lock().unwrap();
    if files.is_empty() {
        leases.remove(owner);
    } else {
        leases.insert(
            owner.into(),
            NativeLease {
                configs: configs.to_vec(),
                _files: files,
            },
        );
    }
    Ok(())
}

fn refresh_native(work: &Path) -> Result<()> {
    // Immutable snapshot/paused owners retain their original lease. Only
    // configs inside this live runtime advance to the newly committed root.
    let mut leases = NATIVE_LEASES.get_or_init(Default::default).lock().unwrap();
    for lease in leases.values_mut() {
        if lease.configs.iter().any(|p| p.starts_with(work)) {
            let files = lease_files(&lease.configs)?;
            lease._files = files;
        }
    }
    Ok(())
}
pub(crate) fn release_native(owner: &str) {
    NATIVE_LEASES
        .get_or_init(Default::default)
        .lock()
        .unwrap()
        .remove(owner);
    super::native_gc::wake();
}
