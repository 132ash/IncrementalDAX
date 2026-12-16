// Research VMM only. A fresh Firecracker process handles a single layered drive.
use std::fs::{File, OpenOptions};
use std::io;
use std::os::fd::{AsRawFd, BorrowedFd, OwnedFd};
use std::os::unix::fs::{FileExt, MetadataExt, OpenOptionsExt};
use std::path::PathBuf;
use std::sync::{Mutex, OnceLock};

use kvm_bindings::{KVM_MEM_READONLY, kvm_userspace_memory_region as Region};

use crate::Vm;
use crate::devices::virtio::block::virtio::io::{AlignedBuf, SyncIoError};
use crate::devices::virtio::pmem::device::Pmem;
use crate::upper::{LogIndex, MutableIndex, Segment, SegmentMapping};
use crate::vstate::memory::{Bytes, GuestAddress, GuestMemoryMmap};

const PAGE: u64 = 4096;
const CHUNK: u64 = 256 * 1024;

#[derive(Debug)]
struct Map {
    ptr: u64,
    len: usize,
}

impl Map {
    fn new(file: &File) -> io::Result<Self> {
        let len = file.metadata()?.len() as usize;
        // SAFETY: The runner keeps every indexed source read-only for the
        // lifetime of all descendants. mmap retains a reference to the inode.
        let ptr = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                len,
                libc::PROT_READ,
                libc::MAP_SHARED,
                file.as_raw_fd(),
                0,
            )
        };
        if ptr == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            ptr: ptr as u64,
            len,
        })
    }

    fn bytes(&self) -> &[u8] {
        // SAFETY: The mapping is immutable and lives as long as self.
        unsafe { std::slice::from_raw_parts(self.ptr as *const u8, self.len) }
    }
}

impl Drop for Map {
    fn drop(&mut self) {
        // SAFETY: This instance owns the mmap allocation.
        unsafe { libc::munmap(self.ptr as *mut _, self.len) };
    }
}

#[derive(Debug)]
struct Sources {
    // One byte per virtual page. Zero denotes a logical hole.
    tags: Map,
    files: Vec<File>,
}

impl Sources {
    fn open(upper: &File, direct: bool) -> io::Result<Option<Self>> {
        let Some(config) = std::env::var_os("SHARE_INDEX") else {
            return Ok(None);
        };
        let dir = PathBuf::from(config);
        let active = std::fs::metadata("upper.raw")?;
        let meta = upper.metadata()?;
        if (active.dev(), active.ino()) != (meta.dev(), meta.ino()) {
            return Ok(None);
        }
        let size = meta.len();
        let tags = Map::new(&File::open(dir.join("index.bin"))?)?;
        if tags.len as u64 * PAGE != size || !size.is_multiple_of(Pmem::ALIGNMENT) {
            return Err(io::Error::other("invalid index length"));
        }
        let paths: Vec<PathBuf> = serde_json::from_reader(File::open(dir.join("layers.json"))?)?;
        let mut files = Vec::new();
        for path in paths {
            let f = OpenOptions::new()
                .read(true)
                .custom_flags(if direct { libc::O_DIRECT } else { 0 })
                .open(path)?;
            let stat = f.metadata()?;
            if stat.len() != size || (stat.ino(), stat.dev()) == (meta.ino(), meta.dev()) {
                return Err(io::Error::other("invalid lower inode"));
            }
            files.push(f);
        }
        if tags.bytes().iter().any(|&t| t as usize > files.len()) {
            return Err(io::Error::other("invalid lower layer ID"));
        }
        PRIVATE
            .set(Mutex::new(vec![0; tags.len]))
            .map_err(|_| io::Error::other("duplicate upper"))?;
        Ok(Some(Self { tags, files }))
    }
}

#[derive(Debug)]
pub(crate) struct Block {
    sources: Sources,
    upper: MutableIndex,
}

impl Block {
    pub(crate) fn open(file: &File, direct: bool) -> io::Result<Option<Self>> {
        let Some(sources) = Sources::open(file, direct)? else {
            return Ok(None);
        };
        if !direct {
            return Err(io::Error::other("layered drive requires direct I/O"));
        }
        Ok(Some(Self {
            sources,
            upper: MutableIndex::new(),
        }))
    }

    pub(crate) fn transfer(
        &mut self,
        file: &File,
        offset: u64,
        mem: &GuestMemoryMmap,
        addr: GuestAddress,
        count: u32,
        write: bool,
    ) -> Result<u32, SyncIoError> {
        let mut page =
            AlignedBuf::new(PAGE as usize, PAGE as usize).ok_or(SyncIoError::BounceBufferAlloc)?;
        let mut pos = offset;
        let mut hits = Vec::new();
        let end = offset
            .checked_add(count as u64)
            .filter(|&n| n <= self.sources.tags.len as u64 * PAGE)
            .ok_or_else(|| SyncIoError::BounceBuffer(io::Error::other("request out of bounds")))?;
        while pos < end {
            let base = pos / PAGE * PAGE;
            let sector = base / 512;
            let start = (pos - base) as usize;
            let len = (end.min(base + PAGE) - pos) as usize;
            let guest = GuestAddress(addr.0 + (pos - offset));
            if !write || len < PAGE as usize {
                hits.clear();
                let private = self.upper.lookup(Segment::new(sector, 8), &mut hits) != 0;
                let tag = self.sources.tags.bytes()[(base / PAGE) as usize];
                if !private && tag == 0 {
                    page.as_mut_slice().fill(0);
                } else {
                    let src = if private {
                        file
                    } else {
                        &self.sources.files[tag as usize - 1]
                    };
                    src.read_exact_at(page.as_mut_slice(), base)
                        .map_err(SyncIoError::BounceBuffer)?;
                }
            }
            let bytes = &mut page.as_mut_slice()[start..start + len];
            if write {
                mem.read_slice(bytes, guest)
                    .map_err(SyncIoError::Transfer)?;
                file.write_all_at(page.as_slice(), base)
                    .map_err(SyncIoError::BounceBuffer)?;
                self.upper
                    .insert(SegmentMapping::new(sector, 8, sector, false, 0));
                mark_private(base, PAGE);
            } else {
                mem.write_slice(bytes, guest)
                    .map_err(SyncIoError::Transfer)?;
            }
            pos += len as u64;
        }
        Ok(count)
    }
}

// Pmem::mmap_ptr points at the private sparse upper. Guest reads of populated
// lower ranges get RO slots into the indexed file. Guest writes to RO memory
// cause a KVM_EXIT_MMIO. Serialize the transition and handle concurrent exits
// during the slot removal/install gap. No patched host or guest ABI is used.
struct Router {
    vm: OwnedFd,
    upper: u64,
    gpa: u64,
    len: u64,
    _maps: Vec<Map>,
    slots: Vec<Region>,
}

static ROUTER: OnceLock<Mutex<Router>> = OnceLock::new();
static PRIVATE: OnceLock<Mutex<Vec<u8>>> = OnceLock::new();

// A sparse file can acquire zero-filled extents through host filesystem
// allocation, even outside the copy-up. Only these marks can override a
// nonzero source page. Holes formerly backed by logical zero are separate.
fn mark_private(offset: u64, size: u64) {
    let mut marks = PRIVATE.get().unwrap().lock().unwrap();
    marks[(offset / PAGE) as usize..((offset + size) / PAGE) as usize].fill(1);
}

pub(crate) fn export_private() -> io::Result<()> {
    use std::io::Write;
    if let Some(lock) = PRIVATE.get() {
        let mut f = File::create_new("private.bin")?;
        f.write_all(&lock.lock().unwrap())?;
        f.sync_all()?;
    }
    Ok(())
}

pub(crate) fn attach(vm: &Vm, pmem: &Pmem) -> io::Result<bool> {
    let Some(sources) = Sources::open(&pmem.file, false)? else {
        return Ok(false);
    };
    if pmem.config.read_only || pmem.config_space.size != pmem.file_len {
        return Err(io::Error::other("invalid writable pmem size or flags"));
    }
    let maps = sources
        .files
        .iter()
        .map(Map::new)
        .collect::<io::Result<Vec<_>>>()?;
    let tags = sources.tags.bytes();
    let mut slots = Vec::new();
    let gpa = pmem.config_space.start;
    let mut i = 0;
    while i < tags.len() {
        let tag = tags[i];
        let start = (i as u64) * PAGE;
        let mut j = i + 1;
        while j < tags.len() && tags[j] == tag && (tag == 0 || (j - i) as u64 * PAGE < CHUNK) {
            j += 1;
        }
        let base = if tag == 0 {
            pmem.mmap_ptr
        } else {
            maps[tag as usize - 1].ptr
        };
        let region = Region {
            slot: vm
                .next_kvm_slot(1)
                .ok_or_else(|| io::Error::other("no KVM slots left"))?,
            flags: if tag == 0 { 0 } else { KVM_MEM_READONLY },
            guest_phys_addr: gpa + start,
            userspace_addr: base + start,
            memory_size: (j - i) as u64 * PAGE,
        };
        vm.set_user_memory_region(region)
            .map_err(io::Error::other)?;
        slots.push(region);
        i = j;
    }
    eprintln!("shale: pmem {} slots, {} layers", slots.len(), maps.len());
    let router = Router {
        // SAFETY: vm lives through the dup call.
        vm: unsafe { BorrowedFd::borrow_raw(vm.fd().as_raw_fd()) }.try_clone_to_owned()?,
        upper: pmem.mmap_ptr,
        gpa,
        len: pmem.file_len,
        _maps: maps,
        slots,
    };
    ROUTER
        .set(Mutex::new(router))
        .map_err(|_| io::Error::other("duplicate pmem device"))?;
    Ok(true)
}

fn set_slot(vm: &OwnedFd, slot: Region) -> io::Result<()> {
    // SAFETY: KVM_SET_USER_MEMORY_REGION on x86_64. All mappings stay live
    // while the VMM is running and the range is bound to the PMEM aperture.
    if unsafe { libc::ioctl(vm.as_raw_fd(), 0x4020ae46, &slot) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

pub(crate) fn mmio(addr: u64, read: Option<&mut [u8]>, write: Option<&[u8]>) -> io::Result<bool> {
    let Some(lock) = ROUTER.get() else {
        return Ok(false);
    };
    let mut r = lock.lock().unwrap();
    if addr < r.gpa || addr - r.gpa >= r.len {
        return Ok(false);
    }
    let i = r.slots.partition_point(|s| s.guest_phys_addr <= addr) - 1;
    let mut slot = r.slots[i];
    let off = addr - slot.guest_phys_addr;
    let size = write.map_or_else(|| read.as_deref().unwrap().len(), |b| b.len());
    if off + size as u64 > slot.memory_size {
        return Err(io::Error::other("cross-slot MMIO"));
    }
    if write.is_some() && slot.flags != 0 {
        let dest = r.upper + (slot.guest_phys_addr - r.gpa);
        // SAFETY: The RO source cannot change. The fresh upper range is
        // disjoint, has the same length, and isn't guest-accessible yet.
        unsafe {
            std::ptr::copy_nonoverlapping(
                slot.userspace_addr as *const u8,
                dest as *mut u8,
                slot.memory_size as usize,
            );
        }
        let data = write.unwrap();
        // SAFETY: Guest access to the destination starts only after the
        // first write is complete. off + data.len() was checked above.
        unsafe {
            std::ptr::copy_nonoverlapping(data.as_ptr(), (dest + off) as *mut u8, data.len())
        };
        mark_private(slot.guest_phys_addr - r.gpa, slot.memory_size);
        set_slot(
            &r.vm,
            Region {
                memory_size: 0,
                ..slot
            },
        )?;
        slot.userspace_addr = dest;
        slot.flags = 0;
        set_slot(&r.vm, slot)?;
        r.slots[i] = slot;
        eprintln!(
            "shale: copy-up {} {}",
            slot.guest_phys_addr - r.gpa,
            slot.memory_size
        );
        return Ok(true);
    }
    let ptr = (slot.userspace_addr + off) as *const std::sync::atomic::AtomicU8;
    // SAFETY: The bounds check above limits this operation to the slot.
    // Atomic accesses allow for a concurrent vCPU touching the same page.
    if let Some(data) = write {
        for (k, &b) in data.iter().enumerate() {
            unsafe { (*ptr.add(k)).store(b, std::sync::atomic::Ordering::Relaxed) };
        }
    }
    if let Some(data) = read {
        for (k, b) in data.iter_mut().enumerate() {
            *b = unsafe { (*ptr.add(k)).load(std::sync::atomic::Ordering::Relaxed) };
        }
    }
    Ok(true)
}
