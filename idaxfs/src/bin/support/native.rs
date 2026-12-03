//! Ordinary ext4 block IO backed only by OverlayBD's native writable index.
#[path = "native_sources.rs"]
mod sources;
use anyhow::{bail, ensure, Context, Result};
use async_trait::async_trait;
use overlaybd::{
    config::UpperMode,
    helper::prepare_runtime_upper,
    image_file::ImageFile,
    image_service::ImageService,
    virtual_file::{IoCtx, VirtualFile},
};
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    os::{fd::AsRawFd, unix::net::UnixListener},
    path::Path,
    sync::{
        atomic::{AtomicU64, Ordering::Relaxed},
        Arc,
    },
    time::Instant,
};
use storage_util::io_ring::{spawn_io_ring_worker, AsyncIoRing};
use tokio::sync::RwLock;
use uvm_ublk::{IOBuffer, UVMUblkCtrlBuilder, UVMUblkDevBuilder, UVMUblkTarget};

#[derive(Default)]
struct Counters {
    reads: AtomicU64,
    writes: AtomicU64,
    flushes: AtomicU64,
    fuas: AtomicU64,
    read_bytes: AtomicU64,
    write_bytes: AtomicU64,
    read_ns: AtomicU64,
    write_ns: AtomicU64,
    sync_ns: AtomicU64,
    barrier_ns: AtomicU64,
}
impl Counters {
    fn value(&self) -> Value {
        json!({"reads":self.reads.load(Relaxed), "writes":self.writes.load(Relaxed),
            "flushes":self.flushes.load(Relaxed), "fuas":self.fuas.load(Relaxed),
            "read_bytes":self.read_bytes.load(Relaxed), "write_bytes":self.write_bytes.load(Relaxed),
            "read_ns":self.read_ns.load(Relaxed), "write_ns":self.write_ns.load(Relaxed),
            "sync_ns":self.sync_ns.load(Relaxed), "barrier_ns":self.barrier_ns.load(Relaxed)})
    }
}
#[derive(Clone)]
struct Target {
    image: Arc<ImageFile>,
    // Shared across all queues. A sync waits for previously admitted IO; the
    // write-preferring lock prevents later IO from passing the pending barrier.
    barrier: Arc<RwLock<()>>,
    stats: Arc<Counters>,
}
fn request_range(desc: ublk_sys::ublksrv_io_desc, bytes: u64) -> Result<(u32, u64, usize)> {
    let op = desc.op_flags & 0xff;
    if op == ublk_sys::UBLK_IO_OP_FLUSH {
        return Ok((op, 0, 0));
    }
    ensure!(
        matches!(
            op,
            ublk_sys::UBLK_IO_OP_READ | ublk_sys::UBLK_IO_OP_WRITE | ublk_sys::UBLK_IO_OP_DISCARD
        ),
        "unsupported block operation"
    );
    // ublk sectors always use 512 bytes, independently of the logical block size.
    let offset = desc
        .start_sector
        .checked_mul(512)
        .context("block offset overflow")?;
    let len = desc.nr_sectors as u64 * 512;
    ensure!(
        offset <= bytes && len <= bytes - offset,
        "block request exceeds image"
    );
    Ok((op, offset, usize::try_from(len)?))
}
impl Target {
    async fn sync(&self) -> Result<()> {
        let start = Instant::now();
        let result = self.image.sync().await;
        self.stats
            .sync_ns
            .fetch_add(start.elapsed().as_nanos() as u64, Relaxed);
        result
    }
    async fn data(
        &self,
        op: u32,
        offset: u64,
        len: usize,
        buf: &mut IOBuffer,
        ring: &AsyncIoRing,
    ) -> Result<i32> {
        let IOBuffer::User(buffer) = buf else {
            bail!("registered buffer unsupported")
        };
        ensure!(len <= buffer.len(), "request exceeds transport buffer");
        let start = Instant::now();
        let done = match op {
            ublk_sys::UBLK_IO_OP_READ => {
                let n = self
                    .image
                    .read_at_into_with_ctx(IoCtx::new(ring), offset, buffer.subslice_mut(0, len))
                    .await?;
                self.stats.reads.fetch_add(1, Relaxed);
                self.stats.read_bytes.fetch_add(n as u64, Relaxed);
                self.stats
                    .read_ns
                    .fetch_add(start.elapsed().as_nanos() as u64, Relaxed);
                n
            }
            ublk_sys::UBLK_IO_OP_WRITE => {
                let n = self
                    .image
                    .write_at_with_ctx(IoCtx::new(ring), offset, buffer.subslice(0, len))
                    .await?;
                self.stats.writes.fetch_add(1, Relaxed);
                self.stats.write_bytes.fetch_add(n as u64, Relaxed);
                self.stats
                    .write_ns
                    .fetch_add(start.elapsed().as_nanos() as u64, Relaxed);
                n
            }
            ublk_sys::UBLK_IO_OP_DISCARD => {
                self.image.discard(offset, len as u64).await?;
                return Ok(0);
            }
            _ => bail!("unsupported data operation"),
        };
        ensure!(done == len, "short native IO: {done}/{len}");
        Ok(done as i32)
    }
    async fn request(
        &self,
        desc: ublk_sys::ublksrv_io_desc,
        buf: &mut IOBuffer,
        ring: &AsyncIoRing,
    ) -> Result<i32> {
        let (op, offset, len) = request_range(desc, self.image.size_bytes())?;
        let fua = desc.op_flags & ublk_sys::UBLK_IO_F_FUA != 0;
        let start = Instant::now();
        if op == ublk_sys::UBLK_IO_OP_FLUSH || fua {
            let _guard = self.barrier.write().await;
            self.stats
                .barrier_ns
                .fetch_add(start.elapsed().as_nanos() as u64, Relaxed);
            let n = if op == ublk_sys::UBLK_IO_OP_FLUSH {
                self.stats.flushes.fetch_add(1, Relaxed);
                0
            } else {
                ensure!(op == ublk_sys::UBLK_IO_OP_WRITE, "FUA requires write");
                self.stats.fuas.fetch_add(1, Relaxed);
                self.data(op, offset, len, buf, ring).await?
            };
            self.sync().await?;
            Ok(n)
        } else {
            let _guard = self.barrier.read().await;
            self.stats
                .barrier_ns
                .fetch_add(start.elapsed().as_nanos() as u64, Relaxed);
            self.data(op, offset, len, buf, ring).await
        }
    }
}
#[async_trait(?Send)]
impl UVMUblkTarget for Target {
    const DEV_NAME: &'static str = "idax-native";
    async fn init(&self, _: u16, _: &AsyncIoRing) -> Result<()> {
        Ok(())
    }
    fn per_slot_extra_buf_len(&self) -> Option<usize> {
        None
    }
    fn ublk_dev_params(&self, info: &ublk_sys::ublksrv_ctrl_dev_info) -> ublk_sys::ublk_params {
        ublk_sys::ublk_params {
            len: std::mem::size_of::<ublk_sys::ublk_params>() as u32,
            types: ublk_sys::UBLK_PARAM_TYPE_BASIC | ublk_sys::UBLK_PARAM_TYPE_DISCARD,
            basic: ublk_sys::ublk_param_basic {
                // The default matches the reference's pre/post-FLUSH protocol.
                // Explicit FUA requests are also handled before completion.
                attrs: ublk_sys::UBLK_ATTR_VOLATILE_CACHE,
                logical_bs_shift: 9,
                physical_bs_shift: 12,
                io_min_shift: 9,
                io_opt_shift: 12,
                max_sectors: info.max_io_buf_bytes >> 9,
                dev_sectors: self.image.size_bytes() >> 9,
                ..Default::default()
            },
            discard: ublk_sys::ublk_param_discard {
                discard_alignment: 512,
                discard_granularity: 512,
                max_discard_sectors: info.max_io_buf_bytes >> 9,
                max_discard_segments: 1,
                ..Default::default()
            },
            ..Default::default()
        }
    }
    async fn handle_io_request(
        self: &Arc<Self>,
        _: u16,
        _: u16,
        desc: ublk_sys::ublksrv_io_desc,
        buf: &mut IOBuffer,
        _: Option<&mut IOBuffer>,
        ring: &AsyncIoRing,
    ) -> i32 {
        match self.request(desc, buf, ring).await {
            Ok(n) => n,
            Err(error) => {
                eprintln!("native block request: {error:#}");
                -error
                    .downcast_ref::<std::io::Error>()
                    .and_then(|e| e.raw_os_error())
                    .unwrap_or(libc::EIO)
            }
        }
    }
}

fn persist(path: &Path, value: &Value) -> Result<()> {
    let pending = path.with_extension("pending");
    let mut file = fs::File::create(&pending)?;
    serde_json::to_writer_pretty(&mut file, value)?;
    file.sync_all()?;
    fs::rename(pending, path)?;
    fs::File::open(path.parent().context("configuration directory")?)?.sync_all()?;
    Ok(())
}
fn initialize(directory: &Path, length: u64, lowers: &[String]) -> Result<()> {
    initialize_mode(directory, length, lowers, UpperMode::LogStructured)
}

fn initialize_mode(directory: &Path, length: u64, lowers: &[String], mode: UpperMode) -> Result<()> {
    let (root, lowers) = if lowers.first().map(String::as_str) == Some("--block-root") {
        ensure!(lowers.len() == 2, "--block-root requires exactly one root path");
        let path = fs::canonicalize(&lowers[1])?;
        let index = overlaybd::shared_index::SharedIndex::open(&path)?;
        ensure!(index.root.image_bytes == length, "block root image size differs");
        (Some(path), &lowers[2..])
    } else { (None, lowers) };
    ensure!(
        length > 0 && length % 4096 == 0,
        "image size must be page aligned"
    );
    fs::create_dir_all(directory)?;
    let directory = fs::canonicalize(directory)?;
    // Never truncate an existing native upper, including an interrupted init.
    for name in ["image.json", "upper.data", "upper.index"] {
        ensure!(
            !directory.join(name).exists(),
            "native image already exists: {name}"
        );
    }
    let lower_configs = lowers
        .iter()
        .map(|p| Ok(json!({"file":fs::canonicalize(p)?})))
        .collect::<Result<Vec<_>>>()?;
    let data = directory.join("upper.data");
    let index = directory.join("upper.index");
    prepare_runtime_upper(&data, Some(&index), length, mode)?;
    fs::File::open(&data)?.sync_all()?;
    fs::File::open(&index)?.sync_all()?;
    persist(
        &directory.join("global.json"),
        &json!({"ioEngine":0, "registryFsVersion":"v2",
        "enableAudit":false, "cacheConfig":{"cacheType":"file", "cacheDir":directory.join("cache"),
        "cacheSizeGB":1}, "download":{"enable":false}}),
    )?;
    persist(
        &directory.join("image.json"),
        &json!({"lowers":lower_configs,"nativeIndex":root,
        "upper":{"mode":mode, "data":data, "index":index}}),
    )
}
async fn open(directory: &Path) -> Result<Arc<ImageFile>> {
    let service = ImageService::from_config_path(directory.join("global.json")).await?;
    ImageFile::recover_native_snapshot(&directory.join("image.json"), &service).await?;
    Ok(Arc::new(
        service
            .create_image_file(directory.join("image.json"))
            .await?,
    ))
}
pub fn main(args: &[String]) -> Result<()> {
    ensure!(args.len() >= 2, "native-init DIRECTORY LENGTH [LOWER...] | native-serve DIRECTORY [QUEUES] | native-export DIRECTORY RAW");
    if args[0] == "native-remove" {
        ensure!(args.len() == 2, "native-remove DEVICE_ID");
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        let (ring, _worker) = spawn_io_ring_worker::<io_uring::squeue::Entry128>(0);
        let mut ctrl = UVMUblkCtrlBuilder::new()
            .dev_id(args[1].parse()?)
            .build(ring)?;
        return runtime.block_on(ctrl.del_dev());
    }
    let directory = Path::new(&args[1]);
    if matches!(args[0].as_str(), "native-init" | "native-init-hybrid") {
        fs::create_dir_all(directory)?;
    }
    let owner = fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(directory.join("native.lock"))?;
    if unsafe { libc::flock(owner.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        return Err(std::io::Error::last_os_error()).context("native image is already owned");
    }
    if matches!(args[0].as_str(), "native-init" | "native-init-hybrid") {
        ensure!(args.len() >= 3, "native-init needs image size");
        return if args[0] == "native-init-hybrid" {
            initialize_mode(directory, args[2].parse()?, &args[3..], UpperMode::HybridLogStructured)
        } else { initialize(directory, args[2].parse()?, &args[3..]) };
    }
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        // Parallel lower-file opens use Tokio's blocking pool. Bound that pool
        // independently of snapshot depth so restored consumers have a fixed
        // thread/stack budget; data IO continues through the io_uring queues.
        .max_blocking_threads(4)
        .enable_all()
        .build()?;
    let image = runtime.block_on(open(directory))?;
    match args[0].as_str() {
        "native-export" => {
            ensure!(args.len() == 3, "native-export needs output path");
            let mut out = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&args[2])?;
            runtime.block_on(async {
                for offset in (0..image.size_bytes()).step_by(1 << 20) {
                    let len = (image.size_bytes() - offset).min(1 << 20) as usize;
                    out.write_all(&image.read_at(offset, len).await?)?;
                }
                Ok::<_, anyhow::Error>(())
            })
        }
        "native-serve" => {
            ensure!(args.len() <= 3, "native-serve accepts a queue count");
            let queues: u16 = args.get(2).map(|s| s.parse()).transpose()?.unwrap_or(1);
            ensure!(matches!(queues, 1 | 2 | 4), "queue count must be 1, 2 or 4");
            let target = Arc::new(Target {
                image,
                barrier: Arc::new(RwLock::new(())),
                stats: Arc::new(Counters::default()),
            });
            let socket = directory.join("control.sock");
            if socket.exists() {
                fs::remove_file(&socket)?;
            }
            let listener = UnixListener::bind(&socket)?;
            let (ring, _worker) = spawn_io_ring_worker::<io_uring::squeue::Entry128>(0);
            let mut device = runtime.block_on(async {
                let ctrl = UVMUblkCtrlBuilder::new()
                    .name("idax-native")
                    .nr_queues(queues)
                    .depth(16 / queues)
                    .max_io_buf_bytes(256 << 10)
                    .build(ring.clone())?;
                UVMUblkDevBuilder::new(ctrl)
                    .set_target((*target).clone())
                    .build()
                    .await
            })?;
            let serve = (|| -> Result<()> {
                runtime.block_on(device.start())?;
                uvm_ublk::wait_for_ublk_dev(device.dev_id())?;
                persist(
                    &directory.join("ublk.json"),
                    &json!({"device":device.device_path(),
                    "id":device.dev_id(), "queues":queues, "depth":16 / queues,
                    "max_io_buf_bytes":256 << 10, "registered_buffer_bytes":4 << 20}),
                )?;
                for stream in listener.incoming() {
                    let mut stream = stream?;
                    let mut line = String::new();
                    match BufReader::new(&stream).read_line(&mut line) {
                        Ok(0) => continue,
                        Ok(_) => {}
                        Err(error) => {
                            eprintln!("native control request: {error}");
                            continue;
                        }
                    }
                    let result = (|| -> Result<sources::Reply> {
                        let request: Value = serde_json::from_str(&line)?;
                        match request["operation"].as_str() {
                            Some("metrics") => Ok(target.stats.value().into()),
                            Some("resident-metrics") => {
                                let [attempts,hits,bytes,errors,mappings,virtual_bytes] =
                                    overlaybd::backend::local::resident_read_statistics();
                                Ok(json!({"attempts":attempts,
                                    "hits":hits,"bytes":bytes,"errors":errors,
                                    "mappings":mappings,"virtual_bytes":virtual_bytes}).into())
                            },
                            Some("shutdown") => Ok(json!({"shutdown":true}).into()),
                            Some("sources") => runtime.block_on(async {
                                let _guard = target.barrier.write().await;
                                sources::resolve(&target.image, &request).await
                            }),
                            Some("compile-block-index") => runtime.block_on(async {
                                let _guard = target.barrier.write().await;
                                let path = Path::new(request["path"].as_str().context("index output path")?);
                                let index = target.image.compile_native_index(path).await?;
                                Ok(json!({"path":index.path,"root":index.root}).into())
                            }),
                            Some("block-root") => runtime.block_on(async {
                                let _guard = target.barrier.write().await;
                                sources::block_root(&target.image, &request).await
                            }),
                            Some("checkpoint") => runtime.block_on(async {
                                let _guard = target.barrier.write().await;
                                let snapshot = target
                                    .image
                                    .native_snapshot(&directory.join("image.json"))
                                    .await?;
                                Ok(serde_json::to_value(snapshot)?.into())
                            }),
                            _ => bail!("unknown native control operation"),
                        }
                    })();
                    let response = result.unwrap_or_else(|e| json!({"error":e.to_string()}).into());
                    if let Err(error) = sources::send(&mut stream, &response) {
                        eprintln!("native control reply: {error:#}");
                    }
                    if response.value["shutdown"] == true {
                        break;
                    }
                }
                Ok(())
            })();
            let stop = runtime.block_on(device.ctrl.stop_dev());
            runtime.block_on(device.wait_for_bg_tasks());
            let id = device.dev_id();
            drop(device);
            let delete =
                runtime.block_on(UVMUblkCtrlBuilder::new().dev_id(id).build(ring)?.del_dev());
            fs::remove_file(socket)?;
            fs::remove_file(directory.join("ublk.json")).ok();
            serve.and(stop).and(delete)
        }
        _ => bail!("unknown native command"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn initialize_block_index(directory: &Path, bytes: u64, mode: UpperMode) -> Result<Arc<ImageFile>> {
        initialize_mode(directory, bytes, &[], mode)?;
        let image = open(directory).await?;
        let index = image.compile_native_index(&directory.join("base-index.json")).await?;
        drop(image);
        let path = directory.join("image.json");
        let mut config: Value = serde_json::from_slice(&fs::read(&path)?)?;
        config["nativeIndex"] = json!(index.path);
        persist(&path, &config)?;
        open(directory).await
    }

    #[test]
    fn native_block_index_generations_and_reopen() -> Result<()> {
        native_block_index_generations_and_reopen_mode(UpperMode::LogStructured)
    }

    #[test]
    fn hybrid_native_block_index_generations_and_reopen() -> Result<()> {
        native_block_index_generations_and_reopen_mode(UpperMode::HybridLogStructured)
    }

    fn native_block_index_generations_and_reopen_mode(mode: UpperMode) -> Result<()> {
        let runtime = tokio::runtime::Builder::new_current_thread().enable_all().build()?;
        runtime.block_on(async {
            let tmp = tempfile::tempdir()?;
            let mut image = initialize_block_index(tmp.path(), 4 << 20, mode).await?;
            let service = ImageService::from_config_path(tmp.path().join("global.json")).await?;
            let mut early = None; let mut latest = Vec::new();
            for generation in 1..=32 {
                let data = vec![0x30 + generation as u8; 65536];
                image.write_at(65536, &data).await?;
                image.sync().await?;
                let snapshot = image.native_snapshot(&tmp.path().join("image.json")).await?;
                assert_eq!(snapshot.payload_copy_bytes, 0);
                let (index, changes) = image.native_index_state().await?;
                index.audit()?; assert!(changes.is_empty());
                assert_eq!(index.root.level, 2);
                assert!(index.root.build.written_nodes <= 2);
                assert!(index.root.sources.len() <= 2 && index.root.nodes.len() <= 2);
                assert_eq!(&image.read_at(65536, 65536).await?[..], &data);
                if generation == 1 { early = Some(snapshot.snapshot_config.clone()); }
                latest.push(snapshot.snapshot_config);
                if latest.len() > 2 { latest.remove(0); }
                if [1, 8, 32].contains(&generation) {
                    drop(image); image = open(tmp.path()).await?;
                    assert_eq!(&image.read_at(65536, 65536).await?[..], &data);
                }
            }
            let old = service.create_image_file(early.context("first cut")?).await?;
            assert_eq!(&old.read_at(65536, 65536).await?[..], &vec![0x31; 65536]);
            let (branch_root, _) = image.native_index_state().await?;
            let branch_dir = tmp.path().join("branch");
            initialize_mode(&branch_dir, 4 << 20,
                &["--block-root".into(), branch_root.path.to_string_lossy().into_owned()], mode)?;
            let branch = open(&branch_dir).await?;
            assert_eq!(&branch.read_at(65536, 4096).await?[..], &[0x50; 4096]);
            branch.write_at(65536, &[0x61; 4096]).await?;
            branch.native_snapshot(&branch_dir.join("image.json")).await?;
            assert_eq!(&image.read_at(65536, 4096).await?[..], &[0x50; 4096]);
            for (path, byte) in latest.iter().zip([0x4f, 0x50]) {
                let cut = service.create_image_file(path).await?;
                assert_eq!(&cut.read_at(65536, 65536).await?[..], &vec![byte; 65536]);
            }
            image.write_at(69632, &[0x71; 4096]).await?; image.sync().await?;
            drop(image); let reopened = open(tmp.path()).await?;
            let (_, changes) = reopened.native_index_state().await?;
            assert!(changes.iter().any(|m| m.offset()*512 <= 69632 && m.end()*512 >= 73728));
            assert_eq!(&reopened.read_at(69632, 4096).await?[..], &[0x71; 4096]);
            assert_eq!(&reopened.read_at(65536, 4096).await?[..], &[0x50; 4096]);
            let reply = sources::block_root(&reopened, &json!({})).await?;
            assert_eq!(reply.files.len(), reply.value["sources"].as_array().unwrap().len());
            assert!(!reply.value["mutable"].as_array().unwrap().is_empty());
            Ok(())
        })
    }

    #[test]
    fn native_block_mutable_transfer_is_bounded() -> Result<()> {
        tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
            let tmp = tempfile::tempdir()?;
            let image = initialize_block_index(tmp.path(), 32 << 20, UpperMode::LogStructured).await?;
            for n in 0..2050 { image.write_at(n * 8192, &[0x41; 4096]).await?; }
            let first = sources::block_root(&image, &json!({})).await?;
            assert_eq!(first.value["mutable"].as_array().unwrap().len(), 2048);
            assert_eq!(first.value["mutable_complete"], false);
            let second = sources::block_root(&image, &json!({"cursor":first.value["cursor"],
                "generation":first.value["root"]["generation"],"mutable_cursor":2048})).await?;
            assert_eq!(second.value["mutable"].as_array().unwrap().len(), 2);
            assert_eq!(second.value["mutable_complete"], true);
            assert!(sources::block_root(&image, &json!({"mutable_cursor":2051})).await.is_err());
            assert!(sources::block_root(&image, &json!({"generation":99})).await.is_err());
            Ok(())
        })
    }

    #[test]
    fn native_block_index_publication_boundary_recovery() -> Result<()> {
        native_block_index_publication_boundary_recovery_mode(UpperMode::LogStructured)
    }

    #[test]
    fn hybrid_native_block_index_publication_boundary_recovery() -> Result<()> {
        native_block_index_publication_boundary_recovery_mode(UpperMode::HybridLogStructured)
    }

    fn native_block_index_publication_boundary_recovery_mode(mode: UpperMode) -> Result<()> {
        let runtime = tokio::runtime::Builder::new_current_thread().enable_all().build()?;
        runtime.block_on(async {
            for cut in ["after-seal-append", "after-upper-create", "after-index-write", "after-restack",
                "after-snapshot-write", "after-image-write", "after-files-sync", "after-upper-directory-sync",
                "after-snapshot-rename", "after-image-rename", "after-config-directory-sync"] {
                let tmp = tempfile::tempdir()?;
                let image = initialize_block_index(tmp.path(), 1 << 20, mode).await?;
                image.write_at(0, &[0x31; 8192]).await?; image.sync().await?;
                let first = image.native_snapshot(&tmp.path().join("image.json")).await?;
                image.write_at(4096, &[0x52; 4096]).await?; image.sync().await?;
                let result = image.native_snapshot_with_boundary(&tmp.path().join("image.json"),
                    |point| { if point == cut { bail!("injected {point}"); } Ok(()) }).await;
                assert!(result.is_err(), "boundary not reached: {cut}"); drop(image);
                for entry in fs::read_dir(tmp.path())? {
                    let path = entry?.path();
                    if path.extension().is_some_and(|ext| ext == "pending") { fs::remove_file(path)?; }
                }
                let recovered = open(tmp.path()).await?;
                recovered.native_index_state().await?.0.audit()?;
                assert_eq!(&recovered.read_at(0, 4096).await?[..], &[0x31; 4096], "{cut}");
                assert_eq!(&recovered.read_at(4096, 4096).await?[..], &[0x52; 4096], "{cut}");
                let service = ImageService::from_config_path(tmp.path().join("global.json")).await?;
                let old = service.create_image_file(&first.snapshot_config).await?;
                assert_eq!(&old.read_at(0, 8192).await?[..], &[0x31; 8192], "{cut}");
                recovered.write_at(8192, &[0x63; 4096]).await?;
                recovered.native_snapshot(&tmp.path().join("image.json")).await?;
                assert_eq!(&recovered.read_at(8192, 4096).await?[..], &[0x63; 4096], "{cut}");
            }
            Ok(())
        })
    }

    #[test]
    fn native_checkpoint_publication_boundary_recovery() -> Result<()> {
        native_checkpoint_publication_boundary_recovery_mode(UpperMode::LogStructured)
    }

    #[test]
    fn hybrid_native_checkpoint_publication_boundary_recovery() -> Result<()> {
        native_checkpoint_publication_boundary_recovery_mode(UpperMode::HybridLogStructured)
    }

    fn native_checkpoint_publication_boundary_recovery_mode(mode: UpperMode) -> Result<()> {
        let runtime = tokio::runtime::Builder::new_current_thread().enable_all().build()?;
        runtime.block_on(async {
            for cut in ["after-seal-append", "after-upper-create", "after-restack",
                "after-snapshot-write", "after-image-write", "after-files-sync",
                "after-upper-directory-sync", "after-snapshot-rename", "after-image-rename",
                "after-config-directory-sync"] {
                let tmp = tempfile::tempdir()?;
                initialize_mode(tmp.path(), 32768, &[], mode)?;
                let image = open(tmp.path()).await?;
                image.write_at(0, &[0x31; 8192]).await?;
                image.sync().await?;
                let previous = image.native_snapshot(&tmp.path().join("image.json")).await?;
                let previous_bytes = fs::read(&previous.sealed_data)?;
                image.write_at(4096, &[0x52; 4096]).await?;
                image.sync().await?;
                let failed = image.native_snapshot_with_boundary(&tmp.path().join("image.json"),
                    |point| { if point == cut { bail!("injected {point}"); } Ok(()) }).await;
                assert!(failed.is_err(), "boundary was not reached: {cut}");
                drop(image);
                // Pending names have no recovery authority. Lose them as on an
                // interrupted publication, then reopen the durable image root.
                for entry in fs::read_dir(tmp.path())? {
                    let path = entry?.path();
                    if path.extension().is_some_and(|extension| extension == "pending") {
                        fs::remove_file(path)?;
                    }
                }
                let recovered = open(tmp.path()).await?;
                assert_eq!(&recovered.read_at(0, 4096).await?[..], &[0x31; 4096], "{cut}");
                assert_eq!(&recovered.read_at(4096, 4096).await?[..], &[0x52; 4096], "{cut}");
                assert_eq!(fs::read(&previous.sealed_data)?, previous_bytes, "{cut}");
                let service = ImageService::from_config_path(tmp.path().join("global.json")).await?;
                let old = service.create_image_file(&previous.snapshot_config).await?;
                assert_eq!(&old.read_at(0, 8192).await?[..], &[0x31; 8192], "{cut}");
                recovered.write_at(8192, &[0x63; 4096]).await?;
                recovered.sync().await?;
                let latest = recovered.native_snapshot(&tmp.path().join("image.json")).await?;
                let reopened = service.create_image_file(&latest.snapshot_config).await?;
                assert_eq!(&reopened.read_at(8192, 4096).await?[..], &[0x63; 4096], "{cut}");
            }
            Ok(())
        })
    }
    #[test]
    fn native_checkpoint_recovery_and_in_place_isolation() -> Result<()> {
        native_checkpoint_recovery_and_in_place_isolation_mode(UpperMode::LogStructured)
    }

    #[test]
    fn hybrid_native_checkpoint_recovery_and_in_place_isolation() -> Result<()> {
        native_checkpoint_recovery_and_in_place_isolation_mode(UpperMode::HybridLogStructured)
    }

    fn native_checkpoint_recovery_and_in_place_isolation_mode(mode: UpperMode) -> Result<()> {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        runtime.block_on(async {
            for cut in ["partial", "sealed", "published"] {
                let tmp = tempfile::tempdir()?;
                initialize_mode(tmp.path(), 32768, &[], mode)?;
                let image = open(tmp.path()).await?;
                image.write_at(0, &[0x31; 8192]).await?;
                image.sync().await?;
                let data = tmp.path().join("upper.data");
                let inode = fs::metadata(&data)?.ino();
                let payload = fs::read(&data)?;
                if cut == "partial" {
                    // A truncated index/trailer append cannot change payload
                    // locations recorded by the synced writable index.
                    fs::OpenOptions::new()
                        .append(true)
                        .open(&data)?
                        .write_all(&[0xee; 1237])?;
                    fs::set_permissions(&data, fs::Permissions::from_mode(0o444))?;
                } else if cut == "sealed" {
                    image.close_seal(&data).await?;
                    fs::File::open(&data)?.sync_all()?;
                } else {
                    let snapshot = image
                        .native_snapshot(&tmp.path().join("image.json"))
                        .await?;
                    assert_eq!(snapshot.payload_copy_bytes, 0);
                }
                drop(image);
                let recovered = open(tmp.path()).await?;
                assert_eq!(&recovered.read_at(0, 8192).await?[..], &[0x31; 8192]);
                assert_eq!(fs::metadata(&data)?.ino(), inode);
                assert!(fs::read(&data)?.starts_with(&payload));
                for generation in 0..16u8 {
                    let expected = vec![0x40 + generation; 4096];
                    recovered.write_at(4096, &expected).await?;
                    recovered.sync().await?;
                    let snapshot = recovered
                        .native_snapshot(&tmp.path().join("image.json"))
                        .await?;
                    // Sealed payloads retain their inode but no writable descriptor.
                    let sealed_inode = fs::metadata(&snapshot.sealed_data)?;
                    for entry in fs::read_dir("/proc/self/fd")? {
                        let entry = entry?;
                        if fs::metadata(entry.path()).map(|m|
                            (m.dev(), m.ino()) == (sealed_inode.dev(), sealed_inode.ino())
                        ).unwrap_or(false) {
                            let fd: i32 = entry.file_name().to_string_lossy().parse()?;
                            assert_eq!(unsafe { libc::fcntl(fd, libc::F_GETFL) } & libc::O_ACCMODE,
                                libc::O_RDONLY, "sealed inode has a writable descriptor");
                        }
                    }
                    let service =
                        ImageService::from_config_path(tmp.path().join("global.json")).await?;
                    let frozen = service.create_image_file(&snapshot.snapshot_config).await?;
                    let runs = frozen.source_runs(4096, 4096).await?;
                    assert!(!runs.is_empty());
                    recovered.write_at(4096, &[0x7f; 4096]).await?;
                    assert_eq!(&frozen.read_at(4096, 4096).await?[..], expected.as_slice());
                    assert_eq!(&recovered.read_at(0, 4096).await?[..], &[0x31; 4096]);
                }
                // A checkpoint with no intervening write must still preserve
                // the lower tags and be independently reopenable.
                for _ in 0..2 {
                    let snapshot = recovered
                        .native_snapshot(&tmp.path().join("image.json"))
                        .await?;
                    let service =
                        ImageService::from_config_path(tmp.path().join("global.json")).await?;
                    let frozen = service.create_image_file(&snapshot.snapshot_config).await?;
                    assert_eq!(&frozen.read_at(4096, 4096).await?[..], &[0x7f; 4096]);
                }
            }
            Ok(())
        })
    }
    #[test]
    fn flush_has_no_range_and_sector_overflow_is_rejected() {
        let desc = |op, sector, count| ublk_sys::ublksrv_io_desc {
            op_flags: op,
            start_sector: sector,
            nr_sectors: count,
            ..Default::default()
        };
        assert_eq!(
            request_range(desc(ublk_sys::UBLK_IO_OP_FLUSH, u64::MAX, u32::MAX), 4096)
                .unwrap()
                .1,
            0
        );
        assert!(request_range(desc(ublk_sys::UBLK_IO_OP_WRITE, u64::MAX, 1), 4096).is_err());
        assert!(request_range(desc(ublk_sys::UBLK_IO_OP_READ, 7, 2), 4096).is_err());
        assert_eq!(
            request_range(desc(ublk_sys::UBLK_IO_OP_READ, 7, 1), 4096)
                .unwrap()
                .1,
            3584
        );
    }
    #[test]
    fn fua_and_flush_drain_other_queues_and_recover() -> Result<()> {
        fua_and_flush_drain_other_queues_and_recover_mode(UpperMode::LogStructured)
    }

    #[test]
    fn hybrid_fua_and_flush_drain_other_queues_and_recover() -> Result<()> {
        fua_and_flush_drain_other_queues_and_recover_mode(UpperMode::HybridLogStructured)
    }

    fn fua_and_flush_drain_other_queues_and_recover_mode(mode: UpperMode) -> Result<()> {
        use std::{
            future::Future,
            task::{Context as TaskContext, Poll, Waker},
        };
        use storage_util::io_ring::AsyncIoRingBuilder;
        let tmp = tempfile::tempdir()?;
        initialize_mode(tmp.path(), 16384, &[], mode)?;
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?
            .block_on(async {
                let image = open(tmp.path()).await?;
                let target = Arc::new(Target {
                    image: image.clone(),
                    barrier: Arc::new(RwLock::new(())),
                    stats: Arc::new(Counters::default()),
                });
                let ring = AsyncIoRingBuilder::new()
                    .nr_sparse_buffer(4)
                    .nr_sparse_file(4)
                    .sqe_entries(8)
                    .cqe_entries(16)
                    .build()?;
                let mut buffer =
                    IOBuffer::User(uvm_ublk::UserBuffer::new(ring.clone(), 4096, 512).await?);
                let desc = |flags, sector| ublk_sys::ublksrv_io_desc {
                    op_flags: flags,
                    start_sector: sector,
                    nr_sectors: 8,
                    ..Default::default()
                };
                if let IOBuffer::User(buf) = &buffer {
                    buf.subslice_mut(0, 4096).fill(0x53);
                }
                // Hold another queue's admission while a FUA requests its barrier.
                let earlier = target.barrier.read().await;
                let mut fua = Box::pin(target.handle_io_request(
                    1,
                    0,
                    desc(ublk_sys::UBLK_IO_OP_WRITE | ublk_sys::UBLK_IO_F_FUA, 8),
                    &mut buffer,
                    None,
                    &ring,
                ));
                assert!(matches!(
                    fua.as_mut()
                        .poll(&mut TaskContext::from_waker(Waker::noop())),
                    Poll::Pending
                ));
                assert_eq!(image.write_at(0, &[0x31; 4096]).await?, 4096);
                drop(earlier);
                assert_eq!(fua.await, 4096);
                let recovered = open(tmp.path()).await?;
                assert_eq!(&recovered.read_at(0, 4096).await?[..], &[0x31; 4096]);
                assert_eq!(&recovered.read_at(4096, 4096).await?[..], &[0x53; 4096]);
                drop(recovered);
                if let IOBuffer::User(buf) = &buffer {
                    buf.subslice_mut(0, 4096).fill(0x79);
                }
                assert_eq!(
                    target
                        .handle_io_request(
                            0,
                            0,
                            desc(ublk_sys::UBLK_IO_OP_WRITE, 0),
                            &mut buffer,
                            None,
                            &ring
                        )
                        .await,
                    4096
                );
                assert_eq!(
                    target
                        .handle_io_request(
                            1,
                            0,
                            desc(ublk_sys::UBLK_IO_OP_FLUSH, u64::MAX),
                            &mut buffer,
                            None,
                            &ring
                        )
                        .await,
                    0
                );
                assert_eq!(
                    &open(tmp.path()).await?.read_at(0, 4096).await?[..],
                    &[0x79; 4096]
                );
                assert_eq!(target.stats.fuas.load(Relaxed), 1);
                assert_eq!(target.stats.flushes.load(Relaxed), 1);
                // Reject oversized buffers as a request error, without panicking.
                let mut oversized = desc(ublk_sys::UBLK_IO_OP_WRITE, 0);
                oversized.nr_sectors = 16;
                assert!(
                    target
                        .handle_io_request(0, 0, oversized, &mut buffer, None, &ring)
                        .await
                        < 0
                );
                Ok::<_, anyhow::Error>(())
            })
    }

    #[test]
    fn source_lookup_respects_upper_priority_and_retains_sealed_owner() -> Result<()> {
        use overlaybd::{
            backend::local::LocalFile,
            index_file::{create_file_rw, LayerInfo, PageSource},
        };
        let tmp = tempfile::tempdir()?;
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?
            .block_on(async {
                let data = tmp.path().join("lower.data");
                let lower = create_file_rw(LayerInfo::new(
                    Arc::new(LocalFile::new(&data)?),
                    Some(Arc::new(LocalFile::new(tmp.path().join("lower.index"))?)),
                    16384,
                ))
                .await?;
                lower.write_at(0, &[0x31; 8192]).await?;
                lower.discard(8192, 4096).await?;
                lower.write_at(12288, &[0x17; 512]).await?;
                lower.write_at(4096, &[0x19; 4096]).await?;
                assert!(
                    lower.close_seal().await?.is_none(),
                    "local layers omit content digests"
                );
                lower.sync().await?;
                drop(lower);
                let directory = tmp.path().join("image");
                initialize(&directory, 16384, &[data.to_string_lossy().into_owned()])?;
                let config_before = fs::read(directory.join("image.json"))?;
                let image = open(&directory).await?;
                let PageSource::Immutable(source) = image.page_source(0).await? else {
                    bail!("sealed page did not resolve to an immutable source");
                };
                assert_eq!(source.offset() % 4096, 0);
                // The second page's appended payload starts at a 512-byte offset.
                assert!(matches!(
                    image.page_source(4096).await?,
                    PageSource::Buffered
                ));
                assert!(matches!(image.page_source(8192).await?, PageSource::Zero));
                assert!(matches!(
                    image.page_source(12288).await?,
                    PageSource::Buffered
                ));
                image.write_at(0, &[0x53; 512]).await?;
                assert!(matches!(image.page_source(0).await?, PageSource::Buffered));
                image.write_at(4096, &[0x79; 4096]).await?;
                assert!(matches!(
                    image.page_source(4096).await?,
                    PageSource::Buffered
                ));
                assert!(image.page_source(1).await.is_err());
                image.sync().await?;
                assert_eq!(fs::read(directory.join("image.json"))?, config_before);
                assert!(!directory.join("cache/premerged-index").exists());
                drop(image);
                let mut bytes = [0; 4096];
                source.read_into(&mut bytes).await?;
                assert_eq!(bytes, [0x31; 4096]);
                Ok::<_, anyhow::Error>(())
            })
    }

    #[test]
    fn native_runs_cover_mixed_boundaries_and_export_the_held_inode() -> Result<()> {
        use overlaybd::{
            backend::local::LocalFile,
            index_file::{create_file_rw, LayerInfo, PageSource},
        };
        use std::os::fd::FromRawFd;
        use std::os::unix::fs::{FileExt, MetadataExt};
        let tmp = tempfile::tempdir()?;
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?
            .block_on(async {
                let data = tmp.path().join("lower.data");
                let lower = create_file_rw(LayerInfo::new(
                    Arc::new(LocalFile::new(&data)?),
                    Some(Arc::new(LocalFile::new(tmp.path().join("lower.index"))?)),
                    65536,
                ))
                .await?;
                lower.write_at(0, &[0x31; 32768]).await?;
                lower.discard(32768, 8192).await?;
                lower.write_at(40960, &[0x52; 512]).await?;
                lower.close_seal().await?;
                lower.sync().await?;
                drop(lower);
                let directory = tmp.path().join("image");
                initialize(&directory, 65536, &[data.to_string_lossy().into_owned()])?;
                let image = open(&directory).await?;
                let runs = image.source_runs(0, 65536).await?;
                assert_eq!(runs.len(), 3);
                assert_eq!(runs.iter().map(|r| r.length).sum::<u64>(), 65536);
                assert_eq!(runs[0].length, 32768);
                assert!(matches!(runs[1].source, PageSource::Zero));
                assert!(matches!(runs[2].source, PageSource::Buffered));
                let reply = sources::resolve(&image, &json!({"offset":0,"length":65536})).await?;
                assert_eq!(reply.files.len(), 1);
                assert_eq!(reply.value["runs"][0]["kind"], "immutable");
                // Receive the descriptor with only the first JSON byte, then read
                // the remaining frame. Stream framing must not duplicate or lose
                // the inode reference when data and ancillary messages are split.
                let (mut sender, receiver) = std::os::unix::net::UnixStream::pair()?;
                receiver.set_read_timeout(Some(std::time::Duration::from_secs(2)))?;
                sources::send(&mut sender, &reply)?;
                let mut byte = [0u8; 1];
                let mut control = [0usize; 8];
                let mut iov = libc::iovec {
                    iov_base: byte.as_mut_ptr().cast(),
                    iov_len: byte.len(),
                };
                let mut message: libc::msghdr = unsafe { std::mem::zeroed() };
                message.msg_iov = &mut iov;
                message.msg_iovlen = 1;
                message.msg_control = control.as_mut_ptr().cast();
                message.msg_controllen = std::mem::size_of_val(&control);
                let file = unsafe {
                    assert_eq!(
                        libc::recvmsg(receiver.as_raw_fd(), &mut message, libc::MSG_CMSG_CLOEXEC),
                        1
                    );
                    assert_eq!(message.msg_flags & libc::MSG_CTRUNC, 0);
                    let header = libc::CMSG_FIRSTHDR(&message);
                    assert!(!header.is_null());
                    assert_eq!((*header).cmsg_level, libc::SOL_SOCKET);
                    assert_eq!((*header).cmsg_type, libc::SCM_RIGHTS);
                    assert_eq!(
                        (*header).cmsg_len,
                        libc::CMSG_LEN(std::mem::size_of::<i32>() as _) as usize
                    );
                    fs::File::from_raw_fd(libc::CMSG_DATA(header).cast::<i32>().read_unaligned())
                };
                let mut frame = String::from_utf8(byte.to_vec())?;
                BufReader::new(&receiver).read_line(&mut frame)?;
                assert_eq!(serde_json::from_str::<Value>(&frame)?, reply.value);
                assert_eq!(
                    unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFL) } & libc::O_ACCMODE,
                    libc::O_RDONLY
                );
                assert_ne!(
                    unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFD) } & libc::FD_CLOEXEC,
                    0
                );
                assert_eq!(file.metadata()?.ino(), fs::metadata(&data)?.ino());
                let physical = reply.value["runs"][0]["file_offset"].as_u64().unwrap();
                drop(receiver);
                assert!(sources::send(&mut sender, &reply).is_err());
                drop(reply);
                // Active writes splitting a sealed page make the entire page buffered.
                image.write_at(3584, &[0x73; 1024]).await?;
                let changed = image.source_runs(0, 16384).await?;
                assert_eq!(changed.len(), 2);
                assert_eq!(changed[0].length, 8192);
                assert!(matches!(changed[0].source, PageSource::Buffered));
                assert!(matches!(changed[1].source, PageSource::Immutable(_)));
                assert!(image.source_runs(0, 0).await.is_err());
                assert!(image.source_runs(1, 4096).await.is_err());
                assert!(image.source_runs(61440, 8192).await.is_err());
                assert!(
                    sources::resolve(&image, &json!({"offset":0,"length":(256u64<<20)+4096}))
                        .await
                        .is_err()
                );
                drop(image);
                fs::rename(&data, tmp.path().join("renamed.data"))?;
                fs::write(&data, [0x99; 4096])?;
                let mut bytes = [0; 4096];
                file.read_exact_at(&mut bytes, physical)?;
                assert_eq!(bytes, [0x31; 4096]);
                Ok::<_, anyhow::Error>(())
            })
    }

    #[test]
    fn native_index_recovers_changed_patterns_and_zero_overrides() -> Result<()> {
        let tmp = tempfile::tempdir()?;
        initialize(tmp.path(), 16384, &[])?;
        assert!(initialize(tmp.path(), 16384, &[]).is_err());
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?
            .block_on(async {
                let image = open(tmp.path()).await?;
                for byte in [0x31, 0x53, 0x79] {
                    image.write_at(0, &[byte; 8192]).await?;
                    image.sync().await?;
                }
                image.discard(4096, 4096).await?;
                image.sync().await?;
                drop(image);
                let image = open(tmp.path()).await?;
                assert_eq!(&image.read_at(0, 4096).await?[..], &[0x79; 4096]);
                assert_eq!(&image.read_at(4096, 8192).await?[..], &[0; 8192]);
                Ok::<_, anyhow::Error>(())
            })
    }
}
