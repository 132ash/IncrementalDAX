// SPDX-License-Identifier: Apache-2.0
// Only the host supplies FDs. The guest selects neither RAM nor a source.
use crate::vstate::vm::LATE_GPA;
use std::io::Read;
use std::os::unix::fs::FileExt;

#[derive(Debug)]
struct Lease {
    channel: File,
    reader: File,
    token: u64,
    offset: u64,
    pool: usize,
    ram: usize,
    slot: u32,
    mode: u64,
}

#[derive(Debug, Default)]
struct Late {
    lease: Option<Lease>,
    finished: Option<u64>,
    logical: Option<u64>,
    op: Option<u64>,
    rejected: u64,
    fallback_copy: u64,
    old_pte: Option<u64>,
    response: Option<u64>,
}

fn mapped(result: *mut libc::c_void) -> io::Result<usize> {
    if result == libc::MAP_FAILED {
        return Err(io::Error::last_os_error());
    }
    Ok(result as usize)
}

// The device mutex serializes slot changes and the capture barrier.
// Never resume a guest after an incomplete slot change.
fn route(vm: &Vm, slot: u32, address: usize) {
    let mut region = kvm_bindings::kvm_userspace_memory_region {
        slot,
        flags: 0,
        guest_phys_addr: LATE_GPA,
        memory_size: 0,
        userspace_addr: 0,
    };
    vm.set_user_memory_region(region)
        .expect("detach reserved page");
    region.memory_size = PAGE;
    region.userspace_addr = address as u64;
    vm.set_user_memory_region(region)
        .expect("attach reserved page");
}

fn request(value: u64, mode: u64) -> Option<(u64, u64)> {
    let op = value % PAGE;
    let logical = value - op;
    match op {
        0 => Some((logical, 0)),
        1 if mode == 2 && logical > 0 => Some((logical, 1)),
        2 if mode == 3 && logical > 0 => Some((logical, 2)),
        _ => None,
    }
}

impl Idax {
    fn late_arm(&mut self, r: &Value, fds: Vec<File>) -> io::Result<Value> {
        if !self.late_cold || self.late.lease.is_some() || self.late.finished.is_some() {
            return Err(invalid("late reservation unavailable"));
        }
        let vm = self.vm.upgrade().ok_or_else(|| invalid("missing VM"))?;
        let slot = vm
            .common
            .late_slot
            .ok_or_else(|| invalid("requires 8 GiB"))?;
        let [writer, reader, channel]: [File; 3] = fds
            .try_into()
            .map_err(|_| invalid("expected two file FDs and a channel"))?;
        let token = number(r, "token")?;
        let offset = number(r, "offset")?;
        let mode = number(r, "mode")?;
        if !(1..=3).contains(&mode)
            || offset < PAGE
            || offset % PAGE != 0
            || token == 0
            || channel.metadata()?.mode() & libc::S_IFMT != libc::S_IFSOCK
        {
            return Err(invalid("invalid late slot"));
        }
        for (f, access) in [(&writer, libc::O_RDWR), (&reader, libc::O_RDONLY)] {
            let m = f.metadata()?;
            let flags = unsafe { libc::fcntl(f.as_raw_fd(), libc::F_GETFL) };
            if !m.is_file()
                || m.nlink() != 1
                || !inside(offset, PAGE, 0, m.len())
                || m.dev() != number(r, "device")?
                || m.ino() != number(r, "inode")?
                || flags < 0
                || flags & libc::O_ACCMODE != access
            {
                return Err(invalid("wrong upper file or access"));
            }
        }
        let gpa = GuestAddress(LATE_GPA);
        let region = self
            .mem
            .find_region(gpa)
            .ok_or_else(|| invalid("missing cold DRAM"))?;
        if !region.can_discard_held(LATE_GPA, PAGE) {
            return Err(invalid("requires private DRAM"));
        }
        let ram = self.mem.get_host_address(gpa).map_err(io::Error::other)? as usize;
        // Virtio buffers can only refer to the original GuestMemory range.
        let pool = mapped(unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                PAGE as usize,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                writer.as_raw_fd(),
                offset as _,
            )
        })?;
        drop(writer);
        route(&vm, slot, pool);
        syscall(unsafe { libc::mprotect(ram as *mut _, PAGE as usize, libc::PROT_NONE) })
            .expect("guard DMA aperture");
        self.late.lease = Some(Lease {
            channel,
            reader,
            token,
            offset,
            pool,
            ram,
            slot,
            mode,
        });
        Ok(json!({"slot":slot,"pool":pool,"ram":ram,"gpa":LATE_GPA,"length":PAGE}))
    }
    fn late_submit(&mut self, value: u64) -> io::Result<u64> {
        let Some(lease) = &self.late.lease else {
            self.late.rejected += 1;
            return Ok(2);
        };
        let (logical, op) =
            request(value, lease.mode).ok_or_else(|| invalid("bad binding request"))?;
        let vm = self.vm.upgrade().ok_or_else(|| invalid("VM gone"))?;
        let mut lease = self.late.lease.take().unwrap();
        // Slot removal synchronizes KVM before a rejected version is
        // preserved. Guest writers are excluded by the folio lock.
        let mut region = kvm_bindings::kvm_userspace_memory_region {
            slot: lease.slot,
            flags: 0,
            guest_phys_addr: LATE_GPA,
            memory_size: 0,
            userspace_addr: 0,
        };
        vm.set_user_memory_region(region)
            .map_err(io::Error::other)?;
        let (flags, fd, pos) = if op == 1 {
            (0, lease.reader.as_raw_fd(), lease.offset)
        } else {
            (libc::MAP_ANONYMOUS, -1, 0)
        };
        mapped(unsafe {
            libc::mmap(
                lease.ram as *mut _,
                PAGE as usize,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_PRIVATE | libc::MAP_FIXED | flags,
                fd,
                pos as _,
            )
        })?;
        if op != 1 {
            // The unused reservation can be punched after this fallback.
            unsafe {
                std::ptr::copy_nonoverlapping(
                    lease.pool as *const u8,
                    lease.ram as *mut u8,
                    PAGE as usize,
                )
            };
            self.late.fallback_copy = PAGE;
        }
        syscall(unsafe { libc::munmap(lease.pool as *mut _, PAGE as usize) })?;
        drop(lease.reader);
        region.userspace_addr = lease.ram as u64;
        region.memory_size = PAGE;
        vm.set_user_memory_region(region)
            .map_err(io::Error::other)?;
        self.late.logical = Some(logical);
        self.late.op = Some(op);
        let mut msg = [0u8; 24];
        for (chunk, value) in msg.chunks_exact_mut(8).zip([lease.token, logical, op]) {
            chunk.copy_from_slice(&value.to_le_bytes());
        }
        lease.channel.write_all(&msg)?;
        let mut bytes = [0u8; 8];
        lease.channel.read_exact(&mut bytes)?;
        let reply = u64::from_le_bytes(bytes);
        if !matches!((op, reply), (1, 1) | (0 | 2, 0)) {
            return Err(invalid("ambiguous late completion"));
        }
        self.late.finished = Some(reply);
        Ok(reply)
    }

    fn late_before_discard(&mut self, gpa: u64, len: usize) {
        if self.late.finished.is_none()
            || self.late.old_pte.is_some()
            || !inside(LATE_GPA, PAGE, gpa, len as u64)
        {
            return;
        }
        let Ok(ptr) = self.mem.get_host_address(GuestAddress(LATE_GPA)) else {
            return;
        };
        let mut pte = [0u8; 8];
        if File::open("/proc/self/pagemap")
            .and_then(|f| f.read_exact_at(&mut pte, ptr as u64 / PAGE * 8))
            .is_ok()
        {
            self.late.old_pte = Some(u64::from_le_bytes(pte) >> 61);
        }
    }
}

#[cfg(test)]
mod late_tests {
    use super::*;
    #[test]
    fn late_only_authorized_actions() {
        assert_eq!(request(4097, 2), Some((4096, 1)));
        assert_eq!(request(8194, 3), Some((8192, 2)));
        assert_eq!(request(0, 2), Some((0, 0)));
        for (word, mode) in [(1, 2), (4097, 1), (4097, 3), (4101, 2), (4098, 2)] {
            assert_eq!(request(word, mode), None);
        }
    }
}
