//! Optional kernel block transport over the same epoch owner and persistence path.
use super::*;
use async_trait::async_trait;
use storage_util::io_ring::{spawn_io_ring_worker, AsyncIoRing};
use uvm_ublk::{IOBuffer, UVMUblkCtrlBuilder, UVMUblkDev, UVMUblkDevBuilder, UVMUblkTarget};

struct Target {
    backend: Arc<Mutex<Backend>>,
    length: u64,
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
    runtime: tokio::runtime::Runtime,
    device: UVMUblkDev<Target>,
    _ring: std::thread::JoinHandle<()>,
    control_ring: storage_util::io_ring::IoRingHandle<io_uring::squeue::Entry128>,
}
impl Device {
    pub fn start(backend: Arc<Mutex<Backend>>) -> Result<Self> {
        let (length, directory) = {
            let b = backend.blocking_lock();
            (b.upper.length(), b.directory.clone())
        };
        let runtime = tokio::runtime::Runtime::new()?;
        let (ring, worker) = spawn_io_ring_worker::<io_uring::squeue::Entry128>(0);
        let device = runtime.block_on(async {
            let ctrl = UVMUblkCtrlBuilder::new()
                .name("idax")
                .depth(128)
                .max_io_buf_bytes(1024 * 1024)
                .build(ring.clone())?;
            UVMUblkDevBuilder::new(ctrl)
                .set_target(Target { backend, length })
                .build()
                .await
        })?;
        let mut owner = Self {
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
                    &json!({"device":owner.device.device_path(),"id":owner.device.dev_id()}),
                )
            });
        if let Err(error) = result {
            let _ = owner.stop();
            return Err(error);
        }
        Ok(owner)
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
