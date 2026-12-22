// SPDX-License-Identifier: Apache-2.0
//! IDAX-only single-range virtio DISCARD. Never open a device named by a
//! request. Check the exact async engine FD against this VM's native receipt.
use std::fs;
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering::Relaxed};
use std::time::Instant;

use serde_json::{Value, json};

use super::device::DiskProperties;
use super::io::FileEngine;
use super::request::IoErr;
use super::{CacheType, SECTOR_SIZE};
use crate::devices::virtio::generated::virtio_blk::VIRTIO_BLK_F_DISCARD;
use crate::vstate::memory::{ByteValued, Bytes, GuestAddress, GuestMemoryMmap};

pub(super) const FEATURE: u64 = 1 << VIRTIO_BLK_F_DISCARD;
const BLKDISCARD: libc::c_int = 0x1277;
const SECTOR: u64 = SECTOR_SIZE as u64;
const MAX_SECTORS: u32 = 512;
const ALIGN: u32 = 8;

// There is one IDAX workload disk per process. Each restore starts a fresh
// counter interval. Never consult these process counters for authorization.
static OFFERED: AtomicBool = AtomicBool::new(false);
static ACKED: AtomicBool = AtomicBool::new(false);
static REQUESTS: AtomicU64 = AtomicU64::new(0);
static COMPLETED: AtomicU64 = AtomicU64::new(0);
static SECTORS: AtomicU64 = AtomicU64::new(0);
static FAILED: AtomicU64 = AtomicU64::new(0);
static ELAPSED_NS: AtomicU64 = AtomicU64::new(0);

pub(super) fn observe(id: &str, available: u64, acked: u64) {
    if id == "user_rootfs" {
        OFFERED.store(available & FEATURE != 0, Relaxed);
        ACKED.store(acked & FEATURE != 0, Relaxed);
    }
}

pub(crate) fn counters() -> Value {
    json!({
        "offered": OFFERED.load(Relaxed), "acked": ACKED.load(Relaxed),
        "requests": REQUESTS.load(Relaxed), "completed": COMPLETED.load(Relaxed),
        "sectors": SECTORS.load(Relaxed), "failed": FAILED.load(Relaxed),
        "elapsed_ns": ELAPSED_NS.load(Relaxed)
    })
}

fn invalid() -> io::Error {
    io::Error::from_raw_os_error(libc::EINVAL)
}

fn native_disk(disk: &DiskProperties) -> io::Result<bool> {
    let FileEngine::Async(engine) = &disk.file_engine else {
        return Ok(false);
    };
    let opened = engine.file().metadata()?;
    if !opened.file_type().is_block_device() {
        return Ok(false);
    }
    let receipt: Value = serde_json::from_slice(&fs::read("native/ublk.json")?)?;
    let id = receipt["id"].as_u64().ok_or_else(invalid)?;
    let device = format!("/dev/ublkb{id}");
    let expected = fs::metadata(&device)?;
    let attr = |name: &str| -> io::Result<u64> {
        fs::read_to_string(format!("/sys/block/ublkb{id}/{name}"))?
            .trim()
            .parse()
            .map_err(|_| invalid())
    };
    let granularity = attr("queue/discard_granularity")?;
    Ok(receipt["device"] == device
        && expected.file_type().is_block_device()
        && (opened.dev(), opened.ino(), opened.rdev())
            == (expected.dev(), expected.ino(), expected.rdev())
        && attr("size")? == disk.nsectors
        && attr("ro")? == 0
        && attr("queue/logical_block_size")? == SECTOR
        && attr("queue/discard_max_bytes")? >= u64::from(MAX_SECTORS) * SECTOR
        && granularity > 0
        && (u64::from(ALIGN) * SECTOR).is_multiple_of(granularity))
}

pub(super) fn supported(
    id: &str,
    read_only: bool,
    direct: bool,
    cache: CacheType,
    disk: &DiskProperties,
) -> bool {
    id == "user_rootfs"
        && disk.file_path == "user-rootfs"
        && !read_only
        && direct
        && cache == CacheType::Writeback
        && std::env::var_os("IDAX_CONTROL_SOCKET").is_some()
        && std::env::var("IDAX_BLOCK_DISCARD").as_deref() == Ok("on")
        && native_disk(disk).unwrap_or(false)
}

// Virtio's packed config has 28 bytes between capacity and the three
// little-endian limits. Keep the entire added area read-only.
pub(super) fn config(capacity: u64) -> [u8; 48] {
    let mut bytes = [0; 48];
    bytes[..8].copy_from_slice(&capacity.to_le_bytes());
    bytes[36..40].copy_from_slice(&MAX_SECTORS.to_le_bytes());
    bytes[40..44].copy_from_slice(&1u32.to_le_bytes());
    bytes[44..48].copy_from_slice(&ALIGN.to_le_bytes());
    bytes
}

#[derive(Clone, Copy, Debug)]
#[repr(C)]
pub(super) struct Range {
    sector: u64,
    count: u32,
    flags: u32,
}

// SAFETY: No padding. All bit patterns are valid on the little-endian target.
unsafe impl ByteValued for Range {}

impl Range {
    fn checked_bytes(self, capacity: u64) -> io::Result<[u64; 2]> {
        let count = u64::from(self.count);
        if self.flags != 0
            || !(1..=MAX_SECTORS).contains(&self.count)
            || !self.sector.is_multiple_of(u64::from(ALIGN))
            || !self.count.is_multiple_of(ALIGN)
            || self
                .sector
                .checked_add(count)
                .is_none_or(|end| end > capacity || end > u64::MAX / SECTOR)
        {
            return Err(invalid());
        }
        Ok([self.sector * SECTOR, count * SECTOR])
    }
}

fn submit(disk: &mut DiskProperties, range: Range) -> io::Result<()> {
    let bytes = range.checked_bytes(disk.nsectors)?;
    let FileEngine::Async(engine) = &mut disk.file_engine else {
        return Err(invalid());
    };
    // The sole virtqueue is locked through this call. Leave completed CQEs
    // for Firecracker's usual completion path (dirty tracking and status).
    // No discard is cached, retried or left pending at a snapshot boundary.
    engine.drain(false).map_err(io::Error::other)?;
    if !engine.all_completed().map_err(io::Error::other)? {
        return Err(io::Error::from_raw_os_error(libc::EIO));
    }
    // SAFETY: the engine owns the validated FD and bytes is an initialized
    // [start,length] pair which lives until this synchronous ioctl returns.
    if unsafe { libc::ioctl(engine.file().as_raw_fd(), BLKDISCARD as _, bytes.as_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

pub(super) fn execute(
    disk: &mut DiskProperties,
    mem: &GuestMemoryMmap,
    addr: GuestAddress,
) -> Result<u32, IoErr> {
    REQUESTS.fetch_add(1, Relaxed);
    let start = Instant::now();
    // Only this local copy is validated and issued, even if guest memory changes.
    let result = mem
        .read_obj::<Range>(addr)
        .map_err(IoErr::Guest)
        .and_then(|range| {
            submit(disk, range).map_err(IoErr::Discard)?;
            SECTORS.fetch_add(u64::from(range.count), Relaxed);
            COMPLETED.fetch_add(1, Relaxed);
            Ok(0)
        });
    ELAPSED_NS.fetch_add(start.elapsed().as_nanos() as u64, Relaxed);
    if result.is_err() {
        FAILED.fetch_add(1, Relaxed);
    }
    result
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::FileExt;

    use super::*;
    use crate::devices::virtio::block::persist::BlockConstructorArgs;
    use crate::devices::virtio::block::virtio::device::FileEngineType;
    use crate::devices::virtio::block::virtio::test_utils::{
        RequestDescriptorChain, default_block,
    };
    use crate::devices::virtio::block::virtio::{Request, RequestHeader, VirtioBlock};
    use crate::devices::virtio::device::VirtioDevice;
    use crate::devices::virtio::generated::virtio_blk::*;
    use crate::devices::virtio::queue::{VIRTQ_DESC_F_NEXT, VIRTQ_DESC_F_WRITE};
    use crate::devices::virtio::test_utils::{VirtQueue, default_interrupt, default_mem};
    use crate::snapshot::Persist;

    #[test]
    fn idax_discard_config_and_checked_ranges() {
        let mut disk = default_block(FileEngineType::Async);
        assert!(!native_disk(&disk.disk).unwrap());
        assert_eq!(disk.avail_features & FEATURE, 0);
        disk.avail_features |= FEATURE;
        let mut buf = [0; 12];
        disk.write_config(36, &[0xff; 12]);
        disk.read_config(36, &mut buf);
        assert_eq!(buf, [0, 2, 0, 0, 1, 0, 0, 0, 8, 0, 0, 0]);
        assert!(disk.update_disk_image("/dev/null".into()).is_err());

        let valid = Range {
            sector: 8,
            count: MAX_SECTORS,
            flags: 0,
        };
        assert_eq!(valid.checked_bytes(520).unwrap(), [4096, 262144]);
        assert!(valid.checked_bytes(519).is_err());
        for bad in [
            Range { count: 0, ..valid },
            Range { count: 9, ..valid },
            Range {
                count: 520,
                ..valid
            },
            Range { sector: 1, ..valid },
            Range {
                sector: u64::MAX - 7,
                ..valid
            },
            Range {
                sector: 1 << 55,
                ..valid
            },
            Range { flags: 1, ..valid },
        ] {
            assert!(bad.checked_bytes(u64::MAX).is_err());
        }
    }

    fn setup(chain: &RequestDescriptorChain) {
        chain.set_header(RequestHeader::new(VIRTIO_BLK_T_DISCARD, 0));
        chain.header_desc.len.set(16);
        chain.data_desc.flags.set(VIRTQ_DESC_F_NEXT);
        chain.data_desc.len.set(16);
        chain.status_desc.len.set(1);
    }

    #[test]
    fn idax_discard_rejects_bad_chains_before_issue() {
        let mem = default_mem();
        let vq = VirtQueue::new(GuestAddress(0), &mem, 16);
        let chain = RequestDescriptorChain::new(&vq);
        setup(&chain);
        let parse = || Request::parse(&vq.create_queue().pop().unwrap().unwrap(), &mem, 8);
        parse().unwrap();
        for len in [0, 15, 17, 32] {
            chain.data_desc.len.set(len);
            assert!(parse().is_err());
        }
        setup(&chain);
        chain
            .data_desc
            .flags
            .set(VIRTQ_DESC_F_NEXT | VIRTQ_DESC_F_WRITE);
        assert!(parse().is_err());
        setup(&chain);
        chain.header_desc.len.set(8);
        assert!(parse().is_err());
        setup(&chain);
        chain
            .status_desc
            .flags
            .set(VIRTQ_DESC_F_NEXT | VIRTQ_DESC_F_WRITE);
        assert!(parse().is_err());
        chain.status_desc.flags.set(VIRTQ_DESC_F_WRITE);
        chain.status_desc.addr.set(u64::MAX);
        assert!(parse().is_err());
    }

    #[test]
    fn idax_discard_unnegotiated_read_only_and_ioctl_error() {
        for (offered, acked, readonly) in [
            (false, false, false),
            (true, false, false),
            (true, true, true),
            (true, true, false),
        ] {
            let mem = default_mem();
            let vq = VirtQueue::new(GuestAddress(0), &mem, 16);
            let chain = RequestDescriptorChain::new(&vq);
            setup(&chain);
            let range = Range {
                sector: 0,
                count: 8,
                flags: 0,
            };
            mem.write_obj(range, GuestAddress(0x2000)).unwrap();
            mem.write_obj(0xff_u8, GuestAddress(0x3000)).unwrap();

            let mut block = default_block(FileEngineType::Async);
            block.queues[0] = vq.create_queue();
            block.read_only = readonly;
            if offered {
                block.avail_features |= FEATURE;
            }
            if acked {
                block.acked_features |= FEATURE;
            }
            block.activate(mem.clone(), default_interrupt()).unwrap();
            block.process_virtio_queues().unwrap();
            let status = mem.read_obj::<u8>(GuestAddress(0x3000)).unwrap();
            // BLKDISCARD on the disposable regular file must return IOERR.
            let expected = if acked && !readonly {
                VIRTIO_BLK_S_IOERR
            } else {
                VIRTIO_BLK_S_UNSUPP
            };
            assert_eq!(u32::from(status), expected);
            assert_eq!(vq.used.ring[0].get().len, 1);
        }
    }

    #[test]
    fn idax_discard_orders_async_write_and_snapshot_flush() {
        let mem = default_mem();
        let vq = VirtQueue::new(GuestAddress(0), &mem, 16);
        let mut block = default_block(FileEngineType::Async);
        let chain = RequestDescriptorChain::new(&vq);
        chain.set_header(RequestHeader::new(VIRTIO_BLK_T_OUT, 0));
        chain.data_desc.flags.set(VIRTQ_DESC_F_NEXT);
        mem.write_slice(&[0x6f; 4096], GuestAddress(0x2000))
            .unwrap();
        let put = |index: u16, opcode, body| {
            let base = u64::from(index) * 4096 + 0x4000;
            let i = usize::from(index);
            mem.write_obj(RequestHeader::new(opcode, 0), GuestAddress(base))
                .unwrap();
            vq.dtable[i].set(base, 16, VIRTQ_DESC_F_NEXT, index + 1);
            if body {
                mem.write_obj(
                    Range {
                        sector: 0,
                        count: 8,
                        flags: 0,
                    },
                    GuestAddress(base + 16),
                )
                .unwrap();
                vq.dtable[i + 1].set(base + 16, 16, VIRTQ_DESC_F_NEXT, index + 2);
            }
            vq.dtable[i + if body { 2 } else { 1 }].set(base + 32, 1, VIRTQ_DESC_F_WRITE, 0);
        };
        put(3, VIRTIO_BLK_T_DISCARD, true);
        put(6, VIRTIO_BLK_T_FLUSH, false);
        vq.avail.ring[1].set(3);
        vq.avail.ring[2].set(6);
        vq.avail.idx.set(3);
        block.queues[0] = vq.create_queue();
        block.avail_features |= FEATURE;
        block.acked_features |= FEATURE;
        block.activate(mem.clone(), default_interrupt()).unwrap();
        block.process_virtio_queues().unwrap();
        // Only discard has published its status, but the earlier write is done.
        assert_eq!(vq.used.idx.get(), 1);
        let mut buf = [0; 4096];
        block
            .disk
            .file_engine
            .file()
            .read_exact_at(&mut buf, 0)
            .unwrap();
        assert_eq!(buf, [0x6f; 4096]);
        assert_eq!(
            mem.read_obj::<u8>(GuestAddress(0x7020)).unwrap(),
            VIRTIO_BLK_S_IOERR as u8
        );
        block.prepare_save();
        assert_eq!(vq.used.idx.get(), 3);
        assert_eq!(mem.read_obj::<u8>(GuestAddress(0xa020)).unwrap(), 0);
    }

    #[test]
    fn idax_discard_restore_requires_live_capability() {
        let file = vmm_sys_util::tempfile::TempFile::new().unwrap();
        file.as_file().set_len(4096).unwrap();
        let mut disk = super::super::test_utils::default_block_with_path(
            file.as_path().to_str().unwrap().into(),
            FileEngineType::Async,
        );
        let args = || BlockConstructorArgs { mem: default_mem() };
        VirtioBlock::restore(args(), &disk.save()).unwrap();
        disk.acked_features |= FEATURE;
        assert!(VirtioBlock::restore(args(), &disk.save()).is_err());
        disk.avail_features |= FEATURE;
        assert!(VirtioBlock::restore(args(), &disk.save()).is_err());
    }
}
