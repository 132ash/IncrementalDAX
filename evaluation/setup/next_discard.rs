// SPDX-License-Identifier: Apache-2.0
// This command is synchronous on the calling vCPU. No work survives the
// doorbell return, including partial failure, timeout or DMA reply failure.
use crate::vstate::memory::GuestMemoryExtension;

fn checked_batch(wire: &[u8; 4096], dma: u64) -> io::Result<Vec<(u64, usize)>> {
    let word = |i: usize| u64::from_le_bytes(wire[i * 8..i * 8 + 8].try_into().unwrap());
    let count = word(0) as usize;
    if !(1..=252).contains(&count) || dma % PAGE != 0 || dma.checked_add(PAGE).is_none() {
        return Err(invalid("invalid discard descriptor"));
    }
    let mut end = 0;
    let mut budget = PAGE * 1024;
    let mut spans = Vec::with_capacity(count);
    for i in 0..count {
        let start = word(8 + 2 * i);
        let len = word(9 + 2 * i);
        if (start | len) % PAGE != 0 || len == 0 || start < end || len > budget
            || overlaps(start, len, dma, PAGE) {
            return Err(invalid("invalid discard extent"));
        }
        end = start.checked_add(len).ok_or_else(|| invalid("discard overflow"))?;
        spans.push((start, len as usize));
        budget -= len;
    }
    Ok(spans)
}

impl Idax {
    fn discard_held(&mut self, dma: u64) -> io::Result<()> {
        let start = Instant::now();
        let mut bytes = [0u8; 4096];
        if dma % PAGE != 0 { return Err(invalid("unaligned discard descriptor")); }
        self.mem.read_slice(&mut bytes, GuestAddress(dma)).map_err(io::Error::other)?;
        // Validate the private copy in full before any side effect. Only DRAM
        // owned by this VM, never the device aperture or a shared file slot.
        let spans = checked_batch(&bytes, dma)?;
        for &(gpa, len) in &spans {
            let region = self.mem.find_region(GuestAddress(gpa)).ok_or_else(|| invalid("non-RAM"))?;
            if !region.can_discard_held(gpa, len as u64) {
                return Err(invalid("discard outside private DRAM"));
            }
        }
        let mut reply = [0u64; 8];
        reply[0] = spans.len() as u64;
        let inject = u64::from_le_bytes(bytes[8..16].try_into().unwrap()) == libc::ETIMEDOUT as u64;
        for (n, (gpa, len)) in spans.into_iter().enumerate() {
            // A slow syscall always finishes before returning control. The
            // deadline only cancels work that has not yet started.
            if inject || start.elapsed().as_millis() >= 100 {
                reply[1] = libc::ETIMEDOUT as u64;
                break;
            }
            let addr = GuestAddress(gpa);
            if self.mem.discard_range(addr, len).is_err() {
                // A failed MAP_FIXED replacement can leave a hole under
                // memory pressure. Only return to the guest if the entire
                // slot range is still mapped. Never publish a broken VM.
                let base = self.mem.get_host_address(addr).expect("validated discard start");
                // SAFETY: validated, page-aligned private DRAM, no access to contents.
                if unsafe { libc::madvise(base.cast(), len, libc::MADV_NORMAL) } != 0 {
                    std::process::abort();
                }
                reply[1] = libc::EIO as u64;
                continue;
            }
            let region = self.mem.find_region(addr).ok_or_else(|| invalid("DRAM disappeared"))?;
            region.record_held(gpa, len);
            reply[2] += len as u64 / PAGE;
            reply[4 + n / 64] |= 1 << (n % 64);
        }
        reply[3] = start.elapsed().as_nanos() as u64;
        self.dma_write(dma, &reply)
    }
}

#[cfg(test)]
mod held_tests {
    use super::*;

    #[test]
    fn validate_held_ranges() {
        let run = |desc: &[u64]| {
            let mut wire = [0u8; 4096];
            wire[..8].copy_from_slice(&((desc.len() / 2) as u64).to_le_bytes());
            for (chunk, word) in wire[64..].chunks_mut(8).zip(desc) {
                chunk.copy_from_slice(&word.to_le_bytes());
            }
            checked_batch(&wire, 4096)
        };
        assert_eq!(run(&[8192, 8192, 20480, 4096]).unwrap().len(), 2);
        for bad in [&[][..], &[4096,4096], &[8192,1], &[0,0], &[0,8192],
                    &[8192,8192,12288,4096], &[u64::MAX-4095,4096], &[8192,1025*4096]] {
            assert!(run(bad).is_err());
        }
    }
}
