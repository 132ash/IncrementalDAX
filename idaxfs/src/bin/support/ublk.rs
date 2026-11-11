//! Optional kernel block transport over the same epoch owner and persistence path.
use super::*;
use async_trait::async_trait;
use storage_util::io_ring::{spawn_io_ring_worker, AsyncIoRing};
use uvm_ublk::{IOBuffer, UVMUblkCtrlBuilder, UVMUblkDev, UVMUblkDevBuilder, UVMUblkTarget};
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};

struct Counters {
    // The single ublk queue runs request futures on its local executor.
    // enter/drop contain no yield; atomics also permit control-thread reads.
    start: Instant,
    depth: u64,
    active: AtomicU64,
    peak: AtomicU64,
    saturated_start: AtomicU64,
    saturated_ns: AtomicU64,
    requests: AtomicU64,
    bytes: AtomicU64,
    sizes: [AtomicU64; 9],
}
struct InFlight<'a>(&'a Counters);
impl Counters {
    fn enter(&self, bytes: u64) -> InFlight<'_> {
        self.requests.fetch_add(1, Relaxed);
        self.bytes.fetch_add(bytes, Relaxed);
        if bytes > 0 {
            let bin = (64 - (bytes - 1).leading_zeros()).saturating_sub(12).min(8) as usize;
            self.sizes[bin].fetch_add(1, Relaxed);
        }
        let active = self.active.fetch_add(1, Relaxed) + 1;
        self.peak.fetch_max(active, Relaxed);
        if active == self.depth {
            self.saturated_start.store(self.start.elapsed().as_nanos() as u64, Relaxed);
        }
        InFlight(self)
    }
    fn snapshot(&self) -> Value {
        json!({"active":self.active.load(Relaxed), "peak_in_flight":self.peak.load(Relaxed),
            "saturated_ns":self.saturated_ns.load(Relaxed), "requests":self.requests.load(Relaxed),
            "bytes":self.bytes.load(Relaxed), "size_buckets_4k_to_1m":self.sizes.iter().map(|v|v.load(Relaxed)).collect::<Vec<_>>()})
    }
}
impl Drop for InFlight<'_> {
    fn drop(&mut self) {
        if self.0.active.fetch_sub(1, Relaxed) == self.0.depth {
            self.0.saturated_ns.fetch_add(self.0.start.elapsed().as_nanos() as u64 -
                self.0.saturated_start.load(Relaxed), Relaxed);
        }
    }
}

#[derive(Clone, Copy, Debug, Serialize)]
pub struct Config {
    pub depth: u16,
    pub max_io_buf_bytes: u32,
}

impl Config {
    pub fn parse(args: &[String]) -> Result<Option<Self>> {
        if args.is_empty() {
            return Ok(None);
        }
        ensure!(args[0] == "--ublk", "expected --ublk before transport options");
        let mut config = Self { depth: 16, max_io_buf_bytes: 256 * 1024 };
        let mut depth = false;
        let mut size = false;
        for arg in &args[1..] {
            if let Some(value) = arg.strip_prefix("--ublk-depth=") {
                ensure!(!depth, "duplicate ublk depth");
                config.depth = value.parse()?;
                depth = true;
            } else if let Some(value) = arg.strip_prefix("--ublk-buffer-bytes=") {
                ensure!(!size, "duplicate ublk buffer size");
                config.max_io_buf_bytes = value.parse()?;
                size = true;
            } else {
                anyhow::bail!("unknown transport option: {arg}");
            }
        }
        ensure!((1..=128).contains(&config.depth), "ublk depth must be 1..128");
        ensure!((4096..=1024 * 1024).contains(&config.max_io_buf_bytes)
            && config.max_io_buf_bytes % 4096 == 0, "ublk buffer must be page aligned, 4 KiB..1 MiB");
        Ok(Some(config))
    }
}

struct Target {
    backend: Arc<Mutex<Backend>>,
    length: u64,
    counters: Arc<Counters>,
}
#[async_trait(?Send)]
impl UVMUblkTarget for Target {
    const DEV_NAME: &str = "idax";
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
                attrs: ublk_sys::UBLK_ATTR_VOLATILE_CACHE,
                logical_bs_shift: 12,
                physical_bs_shift: 12,
                io_min_shift: 12,
                io_opt_shift: 12,
                max_sectors: info.max_io_buf_bytes >> 9,
                dev_sectors: self.length >> 9,
                ..Default::default()
            },
            discard: ublk_sys::ublk_param_discard {
                discard_alignment: 4096,
                discard_granularity: 4096,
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
        _: &AsyncIoRing,
    ) -> i32 {
        match self.request(desc, buf).await {
            Ok(n) => n,
            Err(error) => {
                eprintln!("ublk request: {error:#}");
                -libc::EIO
            }
        }
    }
}
impl Target {
    async fn request(&self, desc: ublk_sys::ublksrv_io_desc, buf: &mut IOBuffer) -> Result<i32> {
        let _in_flight = self.counters.enter(desc.nr_sectors as u64 * 512);
        let operation = desc.op_flags & 0xff;
        let fua = desc.op_flags & ublk_sys::UBLK_IO_F_FUA != 0;
        let command = match operation {
            ublk_sys::UBLK_IO_OP_READ => 0,
            ublk_sys::UBLK_IO_OP_WRITE => 1,
            ublk_sys::UBLK_IO_OP_FLUSH => 3,
            ublk_sys::UBLK_IO_OP_DISCARD => 4,
            _ => anyhow::bail!("unsupported block operation"),
        };
        let (offset, length) = if command == 3 {
            (0, 0)
        } else {
            (
                desc.start_sector
                    .checked_mul(512)
                    .context("offset overflow")?,
                desc.nr_sectors as usize * 512,
            )
        };
        ensure!(
            offset <= self.length && length as u64 <= self.length - offset,
            "block range exceeds device"
        );
        let started = Instant::now();
        let mut guard = self.backend.lock().await;
        let mut lock_ns = started.elapsed().as_nanos() as u64;
        let mut dependency_ns = 0;
        if command == 3 || fua {
            loop {
                let dependency = guard.memory.clone();
                drop(guard);
                let started = Instant::now();
                let expected = dependency.as_ref().map(|m| m.task.request_id.clone());
                if let Some(memory) = dependency {
                    tokio::task::spawn_blocking(move || memory.wait()).await??;
                }
                dependency_ns += started.elapsed().as_nanos() as u64;
                let started = Instant::now();
                guard = self.backend.lock().await;
                lock_ns += started.elapsed().as_nanos() as u64;
                if guard.memory.as_ref().map(|m| &m.task.request_id) == expected.as_ref() {
                    break;
                }
            }
        }
        guard.stats.lock_wait_ns += lock_ns;
        guard.stats.dependency_wait_ns += dependency_ns;
        guard.stats.batches += 1;
        let IOBuffer::User(buffer) = buf else {
            anyhow::bail!("registered buffer unsupported")
        };
        let data = if command == 1 {
            buffer.subslice(0, length)
        } else {
            &[]
        };
        let result = guard
            .request_async(command, u16::from(fua), offset, length, data)
            .await?;
        if command == 0 {
            buffer.subslice_mut(0, length).copy_from_slice(&result);
        }
        Ok(if command == 3 || command == 4 {
            0
        } else {
            length as i32
        })
    }
}

pub struct Device {
    counters: Arc<Counters>,
    runtime: tokio::runtime::Runtime,
    device: UVMUblkDev<Target>,
    _ring: std::thread::JoinHandle<()>,
    control_ring: storage_util::io_ring::IoRingHandle<io_uring::squeue::Entry128>,
}
impl Device {
    pub fn start(backend: Arc<Mutex<Backend>>, config: Config) -> Result<Self> {
        let (length, directory) = {
            let b = backend.blocking_lock();
            (b.upper.length(), b.directory.clone())
        };
        let runtime = tokio::runtime::Runtime::new()?;
        let counters = Arc::new(Counters { start: Instant::now(), depth:config.depth as u64,
            active:AtomicU64::new(0), peak:AtomicU64::new(0), saturated_start:AtomicU64::new(0),
            saturated_ns:AtomicU64::new(0), requests:AtomicU64::new(0), bytes:AtomicU64::new(0),
            sizes:std::array::from_fn(|_|AtomicU64::new(0)) });
        let (ring, worker) = spawn_io_ring_worker::<io_uring::squeue::Entry128>(0);
        let device = runtime.block_on(async {
            let ctrl = UVMUblkCtrlBuilder::new()
                .name("idax")
                .depth(config.depth)
                .max_io_buf_bytes(config.max_io_buf_bytes)
                .build(ring.clone())?;
            UVMUblkDevBuilder::new(ctrl)
                .set_target(Target { backend, length, counters:counters.clone() })
                .build()
                .await
        })?;
        let mut owner = Self {
            counters,
            runtime,
            device,
            _ring: worker,
            control_ring: ring,
        };
        let result = owner
            .runtime
            .block_on(owner.device.start())
            .and_then(|_| uvm_ublk::wait_for_ublk_dev(owner.device.dev_id()))
            .and_then(|_| {
                memory_save::save(
                    &directory.join("ublk.json"),
                    &json!({"device":owner.device.device_path(),"id":owner.device.dev_id(),
                        "queues": 1, "depth":config.depth, "max_io_buf_bytes":config.max_io_buf_bytes,
                        "registered_buffer_bytes":u64::from(config.depth) * u64::from(config.max_io_buf_bytes)}),
                )
            });
        if let Err(error) = result {
            let _ = owner.stop();
            return Err(error);
        }
        Ok(owner)
    }
    pub fn metrics(&self) -> Value {
        self.counters.snapshot()
    }
    pub fn stop(mut self) -> Result<()> {
        let stopped = self.runtime.block_on(self.device.ctrl.stop_dev());
        self.runtime.block_on(self.device.wait_for_bg_tasks());
        let id = self.device.dev_id();
        drop(self.device);
        let mut ctrl = UVMUblkCtrlBuilder::new()
            .dev_id(id)
            .build(self.control_ring)?;
        self.runtime.block_on(ctrl.del_dev())?;
        stopped
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn parse(args: &[&str]) -> Result<Option<Config>> {
        Config::parse(&args.iter().map(|s| s.to_string()).collect::<Vec<_>>())
    }
    #[test]
    fn validates_transport_budget_before_creating_a_device() -> Result<()> {
        assert!(parse(&[])?.is_none());
        let default = parse(&["--ublk"])?.unwrap();
        assert_eq!((default.depth, default.max_io_buf_bytes), (16, 262144));
        let small = parse(&["--ublk", "--ublk-depth=16", "--ublk-buffer-bytes=262144"])?.unwrap();
        assert_eq!(u64::from(small.depth) * u64::from(small.max_io_buf_bytes), 4 << 20);
        for args in [vec!["--ublk", "--ublk-depth=0"], vec!["--ublk", "--ublk-depth=129"],
            vec!["--ublk", "--ublk-buffer-bytes=4097"], vec!["--ublk", "--ublk-buffer-bytes=2097152"],
            vec!["--ublk", "--ublk-depth=16", "--ublk-depth=32"], vec!["--unknown"]] {
            assert!(parse(&args).is_err(), "{args:?}");
        }
        Ok(())
    }
}
