// SPDX-License-Identifier: Apache-2.0
//! IDAX platform transport. The aperture is deliberately outside GuestMemory.
//! Control work runs on the VMM event loop; MMIO work runs under this same
//! device mutex. Pausing vCPUs then locking the device is the capture barrier.
use std::collections::{BTreeMap, HashMap};
use std::fs::{File, Permissions};
use std::io::{self, Write};
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::sync::{Arc, Barrier, Mutex, Weak};
use std::time::Instant;

use event_manager::{EventOps, Events, MutEventSubscriber, SubscriberOps};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use vm_memory::{Bytes, GuestMemory, GuestMemoryRegion};
use vmm_sys_util::epoll::EventSet;
use vmm_sys_util::eventfd::EventFd;

use crate::vstate::bus::BusDevice;
use crate::vstate::memory::{GuestAddress, GuestMemoryMmap};
use crate::{EventManager, Vm};

const PAGE: u64 = 4096;
const WINDOW: u64 = 1 << 30;
const CAPACITY: u64 = 64 << 30;
const CONTROL: u64 = 128 << 10;
const MAX_BINDINGS: usize = 1024;
const BUDGET: u64 = 16 << 20;
const SOURCE_IOCTL: libc::c_ulong = 0x4028_aee1;
const PREFAULT_IOCTL: libc::c_ulong = 0xc040_aed5;

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message)
}
fn syscall(result: i32) -> io::Result<()> {
    if result < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}
fn number(v: &Value, key: &str) -> io::Result<u64> {
    v.get(key)
        .and_then(Value::as_u64)
        .ok_or_else(|| invalid(key))
}
fn inside(start: u64, len: u64, base: u64, bytes: u64) -> bool {
    len > 0 && start >= base && start - base < bytes && len <= bytes - (start - base)
}
fn overlaps(a: u64, alen: u64, b: u64, blen: u64) -> bool {
    a < b.saturating_add(blen) && b < a.saturating_add(alen)
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Binding {
    pub index: u64,
    pub generation: u64,
    pub offset: u64,
    pub length: u64,
    pub file_offset: u64,
    pub layer: u64,
    pub device: u64,
    pub inode: u64,
    pub file_size: u64,
    pub refs: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Window {
    pub index: u64,
    pub generation: u64,
    pub source: u64,
    pub length: u64,
    pub offset: u64,
    pub token: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Hint {
    pub index: u64,
    pub generation: u64,
    pub offset: u64,
    pub length: u64,
}

// One sort/linear pass per batch, including the bounded restore hint cache.
// Split merged intervals at the kernel's 16 MiB work bound, without holes.
fn merge_hints(mut hints: Vec<Hint>) -> Vec<Hint> {
    hints.sort_unstable_by_key(|h| (h.index, h.generation, h.offset));
    let mut merged: Vec<Hint> = Vec::new();
    for h in hints {
        if let Some(last) = merged.last_mut() {
            if last.index == h.index && last.generation == h.generation
                && h.offset <= last.offset + last.length
            {
                last.length = (last.offset + last.length).max(h.offset + h.length) - last.offset;
                continue;
            }
        }
        merged.push(h);
    }
    let mut result = Vec::new();
    for h in merged {
        let mut offset = h.offset;
        let end = h.offset + h.length;
        while offset < end {
            let length = BUDGET.min(end - offset);
            result.push(Hint { offset, length, ..h });
            offset += length;
        }
    }
    result
}

#[cfg(test)]
mod batch_tests {
    use super::*;

    #[test]
    fn merged_hints_preserve_exact_pages_and_kernel_bound() {
        let mut seed = 31u64;
        let mut input = Vec::new();
        let mut pages = std::collections::BTreeSet::new();
        for n in 0..1024 {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
            let start = (seed >> 32) % 12000;
            let count = 1 + (seed >> 16) % 512;
            let h = Hint { index: n % 3, generation: n % 2 + 1,
                offset: start * PAGE, length: count * PAGE };
            for page in start..start+count { pages.insert((h.index,h.generation,page)); }
            input.push(h);
        }
        let mut actual = std::collections::BTreeSet::new();
        for h in merge_hints(input) {
            assert!(h.length > 0 && h.length <= BUDGET);
            for page in h.offset/PAGE..(h.offset+h.length)/PAGE {
                assert!(actual.insert((h.index,h.generation,page)), "duplicate page");
            }
        }
        assert_eq!(actual,pages);
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct State {
    pub control: u64,
    pub aperture: u64,
    pub capacity: u64,
    pub irq: u32,
    pub bindings: Vec<Option<Binding>>,
    pub generations: Vec<u64>,
    pub windows: BTreeMap<u64, Window>,
    pub select: u64,
    pub generation: u64,
    pub result: u64,
    pub completed: u64,
    pub sequences: [u64; 2],
    pub eager: bool,
    pub hints: Vec<Hint>,
}

#[derive(Debug)]
pub struct Idax {
    pub state: State,
    base: usize,
    files: Vec<Option<File>>,
    vm: Weak<Vm>,
    mem: GuestMemoryMmap,
    irq: EventFd,
    prefault_vcpus: Vec<File>,
    quiesced: bool,
    restoring: bool,
    source_hints: bool,
    completion_writes: u64,
    source_only_bytes: u64,
    prefault_failures: u64,
}

impl Drop for Idax {
    fn drop(&mut self) {
        // SAFETY: this is our own reservation, never an ordinary RAM mapping.
        unsafe {
            libc::munmap(self.base as *mut _, self.state.capacity as usize);
        }
    }
}

impl Idax {
    pub fn attach(
        vm: &Arc<Vm>,
        events: &mut EventManager,
        vcpu_fds: &[RawFd],
        saved: Option<&State>,
    ) -> io::Result<Option<Arc<Mutex<Self>>>> {
        let Some(socket) = std::env::var_os("IDAX_CONTROL_SOCKET") else {
            return if saved.is_some() {
                Err(invalid("IDAX restore requires control socket"))
            } else {
                Ok(None)
            };
        };
        let state = if let Some(saved) = saved {
            if saved.capacity != CAPACITY
                || saved.bindings.len() != MAX_BINDINGS
                || saved.generations.len() != MAX_BINDINGS
                || !saved.eager
                || saved.hints.len() > 4096
            {
                return Err(invalid("unsupported IDAX snapshot state"));
            }
            saved.clone()
        } else {
            let mut allocator = vm.resource_allocator();
            let control = allocator
                .allocate_32bit_mmio_memory(CONTROL, CONTROL, vm_allocator::AllocPolicy::FirstMatch)
                .map_err(io::Error::other)?;
            let aperture = allocator
                .allocate_64bit_mmio_memory(
                    CAPACITY,
                    CAPACITY,
                    vm_allocator::AllocPolicy::FirstMatch,
                )
                .map_err(io::Error::other)?;
            let irq = allocator.allocate_gsi_legacy(1).map_err(io::Error::other)?[0];
            State {
                control,
                aperture,
                capacity: CAPACITY,
                irq,
                bindings: vec![None; MAX_BINDINGS],
                generations: vec![0; MAX_BINDINGS],
                windows: BTreeMap::new(),
                select: 0,
                generation: 0,
                result: 0,
                completed: 0,
                sequences: [0; 2],
                eager: true,
                hints: Vec::new(),
            }
        };
        if vm
            .guest_memory()
            .iter()
            .any(|r| overlaps(state.aperture, state.capacity, r.start_addr().0, r.len()))
        {
            return Err(invalid("IDAX aperture overlaps RAM"));
        }
        // No per-file memslot and no struct page allocation in the guest here.
        let address = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                state.capacity as usize,
                libc::PROT_READ,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS | libc::MAP_NORESERVE,
                -1,
                0,
            )
        };
        if address == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        let irq = EventFd::new(libc::EFD_NONBLOCK)?;
        let prefault_vcpus = vcpu_fds
            .iter()
            .map(|fd| {
                let fd = unsafe { libc::fcntl(*fd, libc::F_DUPFD_CLOEXEC, 0) };
                if fd < 0 {
                    Err(io::Error::last_os_error())
                } else {
                    Ok(unsafe { File::from_raw_fd(fd) })
                }
            })
            .collect::<io::Result<Vec<_>>>();
        let prefault_vcpus = match prefault_vcpus {
            Ok(fds) if !fds.is_empty() => fds,
            result => {
                unsafe {
                    libc::munmap(address, state.capacity as usize);
                }
                return Err(result.err().unwrap_or_else(|| invalid("no vCPUs")));
            }
        };
        let mut device = Self {
            state,
            base: address as usize,
            files: (0..MAX_BINDINGS).map(|_| None).collect(),
            vm: Arc::downgrade(vm),
            mem: vm.guest_memory().clone(),
            irq,
            prefault_vcpus,
            quiesced: false,
            restoring: saved.is_some(),
            source_hints: false,
            completion_writes: 0,
            source_only_bytes: 0,
            prefault_failures: 0,
        };
        let slot = vm
            .next_kvm_slot(1)
            .ok_or_else(|| invalid("no IDAX memslot"))?;
        unsafe {
            vm.fd()
                .set_user_memory_region(kvm_bindings::kvm_userspace_memory_region {
                    slot,
                    flags: kvm_bindings::KVM_MEM_READONLY,
                    guest_phys_addr: device.state.aperture,
                    memory_size: device.state.capacity,
                    userspace_addr: device.base as u64,
                })
        }
        .map_err(io::Error::other)?;
        let mut probe = [0u64, 0, 0, 0, 5];
        device.source_hints =
            unsafe { libc::ioctl(vm.fd().as_raw_fd(), SOURCE_IOCTL as _, probe.as_mut_ptr()) } == 0;
        if !device.source_hints && std::env::var_os("IDAX_REQUIRE_KVM_SOURCE").is_some() {
            return Err(invalid("host KVM lacks KVM_IDAX_SOURCE"));
        }
        vm.register_irq(&device.irq, device.state.irq)
            .map_err(io::Error::other)?;
        let control = device.state.control;
        let device = Arc::new(Mutex::new(device));
        vm.common
            .mmio_bus
            .insert(device.clone(), control, CONTROL)
            .map_err(io::Error::other)?;
        let listener = UnixListener::bind(&socket)?;
        std::fs::set_permissions(&socket, Permissions::from_mode(0o600))?;
        listener.set_nonblocking(true)?;
        events.add_subscriber(Arc::new(Mutex::new(Control {
            listener,
            device: device.clone(),
            connections: HashMap::new(),
        })));
        Ok(Some(device))
    }

    pub fn boot_args(&self) -> String {
        format!(
            "idax_mmio={:x},{:x},{:x},{} memmap={}K${:#x} idax.lazy_memmap=1",
            self.state.control,
            self.state.aperture,
            self.state.capacity,
            self.state.irq,
            self.state.capacity >> 10,
            self.state.aperture
        )
    }

    pub fn pause(&mut self) {
        self.quiesced = true;
    }
    pub fn resume(&mut self) -> io::Result<()> {
        if self.restoring
            || self
                .state
                .bindings
                .iter()
                .enumerate()
                .any(|(n, b)| b.is_some() && self.files[n].is_none())
        {
            return Err(invalid("IDAX sources/restore-ready incomplete"));
        }
        self.quiesced = false;
        Ok(())
    }
    pub fn save(&self) -> State {
        assert!(
            self.quiesced && !self.restoring,
            "IDAX capture without device barrier"
        );
        self.state.clone()
    }

    fn hint(
        &self,
        index: u64,
        generation: u64,
        offset: u64,
        length: u64,
        op: u64,
    ) -> io::Result<()> {
        if !self.source_hints {
            return Ok(());
        }
        let vm = self.vm.upgrade().ok_or_else(|| invalid("VM stopped"))?;
        let mut args = [index, generation, self.state.aperture + offset, length, op];
        if op == 1 {
            args[2] = 0;
            args[3] = 0;
        }
        syscall(unsafe { libc::ioctl(vm.fd().as_raw_fd(), SOURCE_IOCTL as _, args.as_mut_ptr()) })
    }

    fn validate_hint(&self, h: &Hint) -> io::Result<()> {
        let b = self.binding(h.index, h.generation)?;
        if h.length > BUDGET
            || h.offset.checked_add(h.length).is_none()
            || (h.offset | h.length) % PAGE != 0
            || !inside(h.offset, h.length, b.offset, b.length)
        {
            return Err(invalid("source-only hint coordinates"));
        }
        Ok(())
    }

    fn prepare_source(&mut self, h: Hint) -> io::Result<Value> {
        self.validate_hint(&h)?;
        let started = Instant::now();
        self.hint(h.index, h.generation, h.offset, h.length, 4)?;
        let ioctl_ns = started.elapsed().as_nanos() as u64;
        let updated = Instant::now();
        self.source_only_bytes += h.length;
        self.state.hints.retain(|old| {
            !(old.index == h.index
                && old.generation == h.generation
                && inside(old.offset, old.length, h.offset, h.length))
        });
        if self.state.hints.len() == 4096 {
            self.state.hints.remove(0);
        }
        self.state.hints.push(h);
        Ok(json!({"ioctl_ns":ioctl_ns,"hints_update_ns":updated.elapsed().as_nanos() as u64,
                  "ioctl_count":1}))
    }

    fn prepare_source_batch(&mut self, hints: Vec<Hint>) -> io::Result<Value> {
        if hints.is_empty() || hints.len() > 4096 {
            return Err(invalid("source batch bound: 1..=4096"));
        }
        // Reject the entire batch before making any changes.
        for h in &hints { self.validate_hint(h)?; }
        let started = Instant::now();
        let hints = merge_hints(hints);
        let merge_ns = started.elapsed().as_nanos() as u64;
        let ioctl_started = Instant::now();
        for h in &hints {
            self.hint(h.index, h.generation, h.offset, h.length, 4)?;
            self.source_only_bytes += h.length;
        }
        let ioctl_ns = ioctl_started.elapsed().as_nanos() as u64;
        let count = hints.len();
        let updated = Instant::now();
        let mut all = std::mem::take(&mut self.state.hints);
        all.extend(hints);
        self.state.hints = merge_hints(all);
        // Hints are an optional acceleration cache, not the source registry.
        if self.state.hints.len() > 4096 {
            self.state.hints.drain(..self.state.hints.len() - 4096);
        }
        Ok(json!({"ioctl_ns":ioctl_ns,"hints_update_ns":merge_ns + updated.elapsed().as_nanos() as u64,
                  "ioctl_count":count}))
    }

    fn map(&self, offset: u64, length: u64, fd: RawFd, file_offset: u64) -> io::Result<()> {
        if !inside(offset, length, 0, self.state.capacity)
            || (offset | length | file_offset) % PAGE != 0
        {
            return Err(invalid("unaligned/out of aperture map"));
        }
        let mut flags = libc::MAP_PRIVATE | libc::MAP_FIXED;
        if fd == -1 {
            flags |= libc::MAP_ANONYMOUS;
        }
        let address = (self.base + offset as usize) as *mut libc::c_void;
        // MAP_FIXED invalidates old KVM translations through MMU notifiers.
        if unsafe {
            libc::mmap(
                address,
                length as usize,
                libc::PROT_READ,
                flags,
                fd,
                file_offset as i64,
            )
        } == libc::MAP_FAILED
        {
            return Err(io::Error::last_os_error());
        }
        syscall(unsafe { libc::madvise(address, length as usize, libc::MADV_RANDOM) })?;
        syscall(unsafe { libc::madvise(address, length as usize, libc::MADV_NOHUGEPAGE) })
    }

    fn binding(&self, index: u64, generation: u64) -> io::Result<&Binding> {
        self.state
            .bindings
            .get(index as usize)
            .and_then(Option::as_ref)
            .filter(|b| b.generation == generation && self.files[index as usize].is_some())
            .ok_or_else(|| io::Error::from_raw_os_error(libc::ESTALE))
    }

    fn range_valid(&self, index: u64, generation: u64, offset: u64, length: u64) -> bool {
        let Ok(b) = self.binding(index, generation) else {
            return false;
        };
        if inside(offset, length, b.offset, b.length) {
            return true;
        }
        let mut cursor = offset;
        let Some(end) = offset.checked_add(length) else {
            return false;
        };
        if length == 0 {
            return false;
        }
        while cursor < end {
            let Some((_, w)) = self.state.windows.range(..=cursor).next_back() else {
                return false;
            };
            if w.index != index
                || w.generation != generation
                || !inside(cursor, 1, w.offset, w.length)
            {
                return false;
            }
            cursor = end.min(w.offset + w.length);
        }
        true
    }

    fn prefault(&self, offset: u64, length: u64) -> io::Result<()> {
        if length > BUDGET {
            return Err(invalid("prefault budget exceeded"));
        }
        // A running KVM_RUN owns its vCPU mutex. Never issue this ioctl on
        // another running vCPU: it can wait forever. MMIO uses the calling
        // vCPU after its KVM_RUN exit; restore-ready uses paused vCPU 0.
        let thread = std::thread::current();
        let index = thread
            .name()
            .and_then(|n| n.strip_prefix("fc_vcpu "))
            .and_then(|n| n.parse::<usize>().ok());
        let index = match index {
            Some(n) => n,
            None if self.restoring || self.quiesced => 0,
            _ => return Err(invalid("prefault requires calling or paused vCPU")),
        };
        let vcpu = self
            .prefault_vcpus
            .get(index)
            .ok_or_else(|| invalid("vCPU index"))?;
        let mut args = [self.state.aperture + offset, length, 0, 0, 0, 0, 0, 0];
        while args[1] > 0 {
            let remaining = args[1];
            let rc =
                unsafe { libc::ioctl(vcpu.as_raw_fd(), PREFAULT_IOCTL as _, args.as_mut_ptr()) };
            if rc < 0 {
                let err = io::Error::last_os_error();
                if err.raw_os_error() == Some(libc::EINTR) {
                    continue;
                }
                return Err(err);
            }
            if args[1] >= remaining {
                return Err(invalid("KVM prefault made no progress"));
            }
        }
        Ok(())
    }

    fn window_map(&mut self, w: Window, restore: bool) -> io::Result<()> {
        let b = self.binding(w.index, w.generation)?.clone();
        if w.token == 0
            || !inside(w.source, w.length, b.offset, b.length)
            || !inside(w.offset, w.length, self.state.capacity - WINDOW, WINDOW)
        {
            return Err(invalid("invalid window coordinates"));
        }
        if let Some(existing) = self.state.windows.get(&w.offset) {
            if existing == &w && !restore {
                return Ok(());
            }
        }
        if !restore
            && self
                .state
                .windows
                .values()
                .any(|old| overlaps(w.offset, w.length, old.offset, old.length))
        {
            return Err(io::Error::from_raw_os_error(libc::EEXIST));
        }
        if !restore && b.refs == u64::MAX {
            return Err(invalid("binding refs overflow"));
        }
        self.map(
            w.offset,
            w.length,
            self.files[w.index as usize].as_ref().unwrap().as_raw_fd(),
            b.file_offset + w.source - b.offset,
        )?;
        if let Err(error) = self.hint(w.index, w.generation, w.offset, w.length, 6) {
            self.map(w.offset, w.length, -1, 0)?;
            return Err(error);
        }
        if !restore {
            self.state.bindings[w.index as usize].as_mut().unwrap().refs += 1;
            self.state.windows.insert(w.offset, w.clone());
            // Prefault is an optimization. A failed hint must not turn an
            // already installed mapping into an unacknowledged live token.
            if self.state.eager
                && w.length > PAGE
                && self.prefault(w.offset, w.length.min(BUDGET)).is_err()
            {
                self.prefault_failures += 1;
            }
        }
        Ok(())
    }

    fn window_unmap(&mut self, w: &Window) -> io::Result<()> {
        if self.state.windows.get(&w.offset) != Some(w) {
            return Err(io::Error::from_raw_os_error(libc::ESTALE));
        }
        let b = self.binding(w.index, w.generation)?;
        if b.refs == 0 {
            return Err(invalid("window refs underflow"));
        }
        self.hint(w.index, w.generation, w.offset, w.length, 7)?;
        self.map(w.offset, w.length, -1, 0)?;
        self.state.windows.remove(&w.offset);
        self.state.bindings[w.index as usize].as_mut().unwrap().refs -= 1;
        Ok(())
    }

    fn dma_read(&self, address: u64) -> io::Result<[u64; 8]> {
        if address % 8 != 0 {
            return Err(invalid("unaligned DMA"));
        }
        let mut bytes = [0u8; 64];
        self.mem
            .read_slice(&mut bytes, GuestAddress(address))
            .map_err(io::Error::other)?;
        Ok(std::array::from_fn(|i| {
            u64::from_le_bytes(bytes[i * 8..i * 8 + 8].try_into().unwrap())
        }))
    }
    fn dma_write(&mut self, address: u64, words: &[u64]) -> io::Result<()> {
        let bytes: Vec<u8> = words.iter().flat_map(|w| w.to_le_bytes()).collect();
        // vm-memory writes mark the software bitmap as well as copying bytes.
        self.mem
            .write_slice(&bytes, GuestAddress(address))
            .map_err(io::Error::other)?;
        self.completion_writes += 1;
        Ok(())
    }
    fn window_command(&mut self, dma: u64) -> io::Result<()> {
        let r = self.dma_read(dma)?;
        let w = Window {
            index: r[1],
            generation: r[2],
            source: r[3],
            length: r[4],
            offset: r[5],
            token: r[6],
        };
        let result = match r[0] {
            1 => self.window_map(w, false),
            2 => self.window_unmap(&w),
            3 => {
                let b = self.binding(w.index, w.generation)?;
                if w.length > BUDGET || !inside(w.source, w.length, b.offset, b.length) {
                    Err(invalid("prepare range"))
                } else {
                    self.hint(w.index, w.generation, w.source, w.length, 4)
                }
            }
            _ => Err(invalid("window operation")),
        };
        self.dma_write(
            dma + 56,
            &[result
                .err()
                .map(|e| e.raw_os_error().unwrap_or(libc::EINVAL))
                .unwrap_or(0) as u64],
        )
    }
    fn prepare(&mut self, dma: u64) -> io::Result<()> {
        let r = self.dma_read(dma)?;
        let slot = (r[6] & 1) as usize;
        let valid = r[6] != 0
            && r[3] <= BUDGET
            && (r[2] | r[3]) % PAGE == 0
            && r[5] <= 4
            && self.range_valid(r[0], r[1], r[2], r[3]);
        let result = if !valid {
            Err(io::Error::from_raw_os_error(libc::ESTALE))
        } else {
            let op = if r[2] >= self.state.capacity - WINDOW {
                6
            } else {
                4
            };
            self.hint(r[0], r[1], r[2], r[3], op).and_then(|_| {
                if r[5] == 0 {
                    self.prefault(r[2], r[3])
                } else {
                    Ok(())
                }
            })
        };
        let errno = result
            .err()
            .map(|e| e.raw_os_error().unwrap_or(libc::EIO))
            .unwrap_or(0) as u64;
        self.dma_write(
            dma + 32,
            &[if errno == 0 && r[5] == 0 { r[3] } else { 0 }, errno],
        )?;
        // Sequence is published last, while still under the capture mutex.
        self.dma_write(dma + 56, &[r[6]])?;
        self.state.sequences[slot] = r[6];
        if r[5] < 3 {
            self.state.completed |= 1 << slot;
            self.irq.write(1)?;
        }
        Ok(())
    }

    fn bind(&mut self, request: &Value, file: File) -> io::Result<Value> {
        let index = number(request, "index")?;
        let generation = number(request, "generation")?;
        let offset = number(request, "offset")?;
        let length = number(request, "length")?;
        let file_offset = number(request, "file_offset")?;
        let metadata = file.metadata()?;
        let mode = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GETFL) };
        if index >= MAX_BINDINGS as u64
            || generation == 0
            || mode < 0
            || mode & libc::O_ACCMODE != libc::O_RDONLY
            || !metadata.is_file()
            || metadata.mode() & 0o222 != 0
            || !inside(file_offset, length, 0, metadata.len())
            || !inside(offset, length, 0, self.state.capacity - WINDOW)
            || (offset | length | file_offset) % PAGE != 0
        {
            return Err(invalid("invalid read-only source FD or coordinates"));
        }
        let mut binding = Binding {
            index,
            generation,
            offset,
            length,
            file_offset,
            layer: request
                .get("layer")
                .and_then(Value::as_u64)
                .unwrap_or(index),
            device: metadata.dev(),
            inode: metadata.ino(),
            file_size: metadata.len(),
            refs: 0,
        };
        let n = index as usize;
        if let Some(old) = &self.state.bindings[n] {
            binding.refs = old.refs;
            if old != &binding {
                return Err(io::Error::from_raw_os_error(libc::ESTALE));
            }
            if self.files[n].is_some() {
                return Ok(json!(old));
            }
        } else {
            if self.restoring
                || generation <= self.state.generations[n]
                || self
                    .state
                    .bindings
                    .iter()
                    .flatten()
                    .any(|b| overlaps(offset, length, b.offset, b.length))
            {
                return Err(invalid("overlapping or stale source registration"));
            }
        }
        self.map(offset, length, file.as_raw_fd(), file_offset)?;
        self.hint(index, generation, offset, length, 0)?;
        self.files[n] = Some(file);
        self.state.generations[n] = generation;
        self.state.bindings[n] = Some(binding.clone());
        Ok(json!(binding))
    }

    fn command(&mut self, r: Value, mut fds: Vec<File>) -> io::Result<Value> {
        let op = r["op"].as_str().ok_or_else(|| invalid("operation"))?;
        if op == "query" {
            if r["bindings_only"].as_bool() == Some(true) {
                return Ok(json!({"bindings":self.state.bindings}));
            }
            return Ok(
                json!({"state":self.state,"hva":self.base,"source_hints":self.source_hints,
                "quiesced":self.quiesced,"restoring":self.restoring,
                "completion_writes":self.completion_writes,"memslots":1,
                "source_only_bytes":self.source_only_bytes,"prefault_failures":self.prefault_failures}),
            );
        }
        if self.quiesced && !self.restoring {
            return Err(io::Error::from_raw_os_error(libc::EBUSY));
        }
        if op == "bind" {
            if fds.len() != 1 {
                return Err(invalid("bind requires exactly one SCM_RIGHTS FD"));
            }
            return self.bind(&r, fds.pop().unwrap());
        }
        if !fds.is_empty() {
            return Err(invalid("unexpected FD"));
        }
        match op {
            "release" => {
                let index = number(&r, "index")?;
                let b = self.binding(index, number(&r, "generation")?)?.clone();
                if b.refs != 0 {
                    return Err(io::Error::from_raw_os_error(libc::EBUSY));
                }
                self.hint(index, b.generation, 0, 0, 1)?;
                self.map(b.offset, b.length, -1, 0)?;
                self.state.bindings[index as usize] = None;
                self.files[index as usize] = None;
                self.state.hints.retain(|h| h.index != index);
            }
            "eager" => {
                self.state.eager = r["enabled"].as_bool().ok_or_else(|| invalid("enabled"))?
            }
            "prepare-source" => {
                return self.prepare_source(Hint {
                    index: number(&r, "index")?,
                    generation: number(&r, "generation")?,
                    offset: number(&r, "offset")?,
                    length: number(&r, "length")?,
                });
            }
            "prepare-source-batch" => {
                let hints: Vec<Hint> = serde_json::from_value(r["hints"].clone())
                    .map_err(io::Error::other)?;
                return self.prepare_source_batch(hints);
            }
            "restore-ready" => {
                if !self.restoring {
                    return Err(invalid("not restoring"));
                }
                let restore_started = std::time::Instant::now();
                let budget = if r.get("prefault_budget_bytes").is_some() {
                    number(&r, "prefault_budget_bytes")?
                } else {
                    BUDGET
                };
                if budget > BUDGET || budget % PAGE != 0 {
                    return Err(invalid(
                        "restore prefault budget must be page aligned and <= 16 MiB",
                    ));
                }
                let mut hint_ns = 0u64;
                let mut window_map_ns = 0u64;
                let mut prefault_ns = 0u64;
                for b in self.state.bindings.iter().flatten() {
                    self.binding(b.index, b.generation)?;
                }
                let windows: Vec<_> = self.state.windows.values().cloned().collect();
                let mut remaining = budget;
                for h in self.state.hints.clone() {
                    let hint_started = std::time::Instant::now();
                    let b = self.binding(h.index, h.generation)?;
                    if !inside(h.offset, h.length, b.offset, b.length)
                        || h.length > BUDGET
                        || (h.offset | h.length) % PAGE != 0
                    {
                        return Err(invalid("restored hint coordinates"));
                    }
                    self.hint(h.index, h.generation, h.offset, h.length, 4)?;
                    hint_ns += hint_started.elapsed().as_nanos() as u64;
                    let bytes = remaining.min(h.length).min(128 << 10);
                    if bytes > 0 {
                        let prefault_started = std::time::Instant::now();
                        self.prefault(h.offset, bytes)?;
                        prefault_ns += prefault_started.elapsed().as_nanos() as u64;
                        remaining -= bytes;
                    }
                }
                for w in windows {
                    let map_started = std::time::Instant::now();
                    self.window_map(w.clone(), true)?;
                    window_map_ns += map_started.elapsed().as_nanos() as u64;
                    let bytes = remaining.min(w.length).min(128 << 10);
                    if bytes > 0 {
                        let prefault_started = std::time::Instant::now();
                        self.prefault(w.offset, bytes)?;
                        prefault_ns += prefault_started.elapsed().as_nanos() as u64;
                        remaining -= bytes;
                    }
                }
                self.restoring = false;
                self.quiesced = true;
                return Ok(
                    json!({"prefault_bytes":budget-remaining,"budget_bytes":budget,
                    "hint_count":self.state.hints.len(),"window_count":self.state.windows.len(),
                    "hint_ns":hint_ns,"window_map_ns":window_map_ns,"prefault_ns":prefault_ns,
                    "restore_ns":restore_started.elapsed().as_nanos() as u64}),
                );
            }
            _ => return Err(invalid("unsupported IDAX control operation")),
        }
        Ok(json!({"ok":true}))
    }
}

impl BusDevice for Idax {
    fn read(&mut self, _: u64, offset: u64, data: &mut [u8]) {
        data.fill(0);
        if data.len() != 8 || offset % 8 != 0 {
            return;
        }
        let value = match offset {
            0 => 2,
            8 => self.state.capacity,
            40 => self.state.result,
            56 => self.state.completed,
            4096..=69624 => {
                let n = ((offset - 4096) / 64) as usize;
                let field = (offset - 4096) % 64;
                if let Some(b) = self.state.bindings.get(n).and_then(Option::as_ref) {
                    match field {
                        0 => u64::from(self.files[n].is_some()),
                        8 => b.offset,
                        16 => b.length,
                        24 => b.generation,
                        32 => b.layer,
                        40 => b.refs,
                        48 => b.file_offset,
                        _ => 0,
                    }
                } else if field == 24 {
                    self.state.generations[n]
                } else {
                    0
                }
            }
            _ => 0,
        };
        data.copy_from_slice(&value.to_le_bytes());
    }
    fn write(&mut self, _: u64, offset: u64, data: &[u8]) -> Option<Arc<Barrier>> {
        if data.len() != 8 || self.quiesced || self.restoring {
            return None;
        }
        let value = u64::from_le_bytes(data.try_into().unwrap());
        let result = match offset {
            16 => {
                self.state.select = value;
                Ok(())
            }
            24 => {
                self.state.generation = value;
                Ok(())
            }
            32 => {
                let n = self.state.select;
                match self.binding(n, self.state.generation) {
                    Ok(b) if value == 1 && b.refs < u64::MAX => {
                        self.state.bindings[n as usize].as_mut().unwrap().refs += 1;
                        Ok(())
                    }
                    Ok(b) if value == 2 && b.refs > 0 => {
                        self.state.bindings[n as usize].as_mut().unwrap().refs -= 1;
                        Ok(())
                    }
                    _ => Err(io::Error::from_raw_os_error(libc::ESTALE)),
                }
            }
            48 => self.prepare(value),
            56 => {
                self.state.completed &= !value;
                Ok(())
            }
            64 => self.window_command(value),
            _ => Err(invalid("register")),
        };
        self.state.result = result
            .err()
            .map(|e| e.raw_os_error().unwrap_or(libc::EIO) as u64)
            .unwrap_or(0);
        None
    }
}

#[derive(Debug)]
struct Connection {
    stream: UnixStream,
    bytes: Vec<u8>,
    files: Vec<File>,
    reply: Option<Vec<u8>>,
    written: usize,
}
impl Connection {
    fn receive(&mut self) -> io::Result<bool> {
        let mut bytes = [0u8; 4096];
        let mut ancillary = [0usize; 16];
        let mut iov = libc::iovec {
            iov_base: bytes.as_mut_ptr().cast(),
            iov_len: bytes.len(),
        };
        let mut message: libc::msghdr = unsafe { std::mem::zeroed() };
        message.msg_iov = &mut iov;
        message.msg_iovlen = 1;
        message.msg_control = ancillary.as_mut_ptr().cast();
        message.msg_controllen = std::mem::size_of_val(&ancillary) as _;
        let count = unsafe {
            libc::recvmsg(
                self.stream.as_raw_fd(),
                &mut message,
                libc::MSG_CMSG_CLOEXEC,
            )
        };
        if count < 0 {
            return Err(io::Error::last_os_error());
        }
        unsafe {
            let mut header = libc::CMSG_FIRSTHDR(&message);
            while !header.is_null() {
                if (*header).cmsg_level == libc::SOL_SOCKET
                    && (*header).cmsg_type == libc::SCM_RIGHTS
                {
                    let count = ((*header).cmsg_len as usize - libc::CMSG_LEN(0) as usize)
                        / std::mem::size_of::<i32>();
                    for n in 0..count {
                        self.files.push(File::from_raw_fd(std::ptr::read_unaligned(
                            libc::CMSG_DATA(header).cast::<i32>().add(n),
                        )));
                    }
                }
                header = libc::CMSG_NXTHDR(&message, header);
            }
        }
        if message.msg_flags & libc::MSG_CTRUNC != 0 || self.files.len() > 1 {
            return Err(invalid("ancillary truncation/excess FDs"));
        }
        if count == 0 {
            return Err(io::Error::from(io::ErrorKind::UnexpectedEof));
        }
        self.bytes.extend_from_slice(&bytes[..count as usize]);
        if self.bytes.len() > 512 << 10 {
            return Err(invalid("control message too large"));
        }
        Ok(self.bytes.last() == Some(&b'\n'))
    }
}

#[derive(Debug)]
struct Control {
    listener: UnixListener,
    device: Arc<Mutex<Idax>>,
    connections: HashMap<RawFd, Connection>,
}
impl MutEventSubscriber for Control {
    fn init(&mut self, ops: &mut EventOps) {
        ops.add(Events::new(&self.listener, EventSet::IN))
            .expect("register IDAX control socket");
    }
    fn process(&mut self, event: Events, ops: &mut EventOps) {
        if event.fd() == self.listener.as_raw_fd() {
            while let Ok((stream, _)) = self.listener.accept() {
                if self.connections.len() >= 16 {
                    continue;
                }
                if stream.set_nonblocking(true).is_err() {
                    continue;
                }
                if ops.add(Events::new(&stream, EventSet::IN)).is_ok() {
                    self.connections.insert(
                        stream.as_raw_fd(),
                        Connection {
                            stream,
                            bytes: Vec::new(),
                            files: Vec::new(),
                            reply: None,
                            written: 0,
                        },
                    );
                }
            }
            return;
        }
        let Some(connection) = self.connections.get_mut(&event.fd()) else {
            return;
        };
        if connection.reply.is_none() {
            let received = connection.receive();
            if matches!(&received, Ok(false))
                || matches!(&received,Err(e) if e.kind()==io::ErrorKind::WouldBlock)
            {
                return;
            }
            let result = received
                .and_then(|_| serde_json::from_slice(&connection.bytes).map_err(io::Error::other))
                .and_then(|r| {
                    self.device
                        .lock()
                        .unwrap()
                        .command(r, std::mem::take(&mut connection.files))
                });
            let reply = match result {
                Ok(v) => v,
                Err(e) => json!({"error":e.to_string(),"errno":e.raw_os_error()}),
            };
            let mut bytes = serde_json::to_vec(&reply).unwrap();
            bytes.push(b'\n');
            connection.reply = Some(bytes);
            let _ = ops.modify(Events::new(&connection.stream, EventSet::OUT));
        }
        let reply = connection.reply.as_ref().unwrap();
        while connection.written < reply.len() {
            match connection.stream.write(&reply[connection.written..]) {
                Ok(0) => break,
                Ok(n) => connection.written += n,
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => return,
                Err(_) => break,
            }
        }
        let connection = self.connections.remove(&event.fd()).unwrap();
        let _ = ops.remove(Events::new(&connection.stream, EventSet::OUT));
    }
}
