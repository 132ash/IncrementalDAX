// SPDX-License-Identifier: Apache-2.0
// Trusted snapshot server only. An explicit ZERO is not an inherited hole.
// Apply to fresh private file mappings before KVM registration or device restore.
use super::{GuestMemoryRegion, GuestRegionMmap};
use std::io;
use std::sync::atomic::{AtomicU64, Ordering};

static ZERO_BYTES: AtomicU64 = AtomicU64::new(0);

pub(crate) fn mapped() -> u64 {
    ZERO_BYTES.load(Ordering::Relaxed)
}

fn plan(ranges: &[[u64; 2]], sizes: &[u64]) -> Option<Vec<(usize, usize, usize)>> {
    if ranges.len() > 128 || sizes.iter().any(|n| *n == 0 || n % 4096 != 0) {
        return None;
    }
    let total = sizes.iter().try_fold(0u64, |a, &b| a.checked_add(b))?;
    let (mut last, mut region, mut base) = (0, 0, 0);
    let mut spans = Vec::new();
    for &[mut start, len] in ranges {
        let end = start.checked_add(len)?;
        if start < last || (start | len) % 4096 != 0 || len < 128 << 10 || end > total {
            return None;
        }
        last = end;
        while start < end {
            while base + sizes[region] <= start {
                base += sizes[region];
                region += 1;
            }
            let until = end.min(base + sizes[region]);
            spans.push((region, (start - base) as usize, (until - start) as usize));
            start = until;
        }
    }
    Some(spans)
}

fn install(regions: &[GuestRegionMmap], ranges: &[[u64; 2]]) -> io::Result<u64> {
    let sizes: Vec<_> = regions.iter().map(|r| r.len()).collect();
    let Some(spans) = plan(ranges, &sizes) else {
        return Ok(0);
    };
    let mut mapped = 0;
    for (i, offset, len) in spans {
        // SAFETY: all spans were checked, non-overlapping, page-aligned and
        // strictly inside reserved regions. No guest, DMA, or other accessor
        // exists yet. A failed MAP_FIXED may leave a hole: abort this restore.
        let ptr = unsafe { regions[i].as_ptr().add(offset).cast() };
        let result = unsafe {
            libc::mmap(ptr, len, libc::PROT_READ | libc::PROT_WRITE,
                      libc::MAP_FIXED | libc::MAP_ANONYMOUS | libc::MAP_PRIVATE, -1, 0)
        };
        if result != ptr {
            return Err(io::Error::last_os_error());
        }
        mapped += len as u64;
    }
    Ok(mapped)
}

pub(crate) fn restore(regions: &[GuestRegionMmap]) -> io::Result<()> {
    if std::env::var("IDAX_HOST_SOURCE").as_deref() != Ok("off")
        || std::env::var_os("IDAX_CONTROL_SOCKET").is_none() {
        return Ok(());
    }
    let Ok(raw) = std::env::var("IDAX_RESTORE_ZERO") else { return Ok(()); };
    if raw.len() <= 8192 {
        if let Ok(ranges) = serde_json::from_str::<Vec<[u64;2]>>(&raw) {
            ZERO_BYTES.store(install(regions, &ranges)?, Ordering::Relaxed);
        }
    }
    Ok(())
}

#[cfg(test)]
mod holes_tests {
    use super::*;
    use crate::vstate::memory::{snapshot_file, Bytes, GuestAddress, MemoryRegionAddress};
    use std::fs::File;
    use std::os::unix::fs::FileExt;
    use std::os::fd::FromRawFd;

    const N: u64 = 128 << 10;
    #[test]
    fn validate_entire_list_before_mapping() {
        let sizes = [N, 3*N];
        assert_eq!(plan(&[[4096, 2*N]], &sizes),
                   Some(vec![(0,4096,(N-4096) as usize),(1,0,(N+4096) as usize)]));
        for bad in [[0,N], [N,4096], [N+1,N], [2*N,N+1], [4*N,N], [N,u64::MAX]] {
            assert_eq!(plan(&[[0,N], bad], &sizes), None);
        }
        assert!(plan(&[[0,N];129], &sizes).is_none());
    }

    #[test]
    fn zero_on_demand_siblings_and_gap() {
        // SAFETY: memfd_create returns a new owned file descriptor.
        let fd = unsafe { libc::memfd_create(c"test".as_ptr(), 0) };
        assert!(fd >= 0);
        let f = unsafe { File::from_raw_fd(fd) };
        f.set_len(N*4).unwrap();
        for off in [0, N, 3*N] { f.write_all_at(&[7], off).unwrap(); }
        let map = || snapshot_file(f.try_clone().unwrap(),
            [(GuestAddress(0), N as usize), (GuestAddress(8*N), 3*N as usize)].into_iter(), true).unwrap();
        let a = map();
        let b = map();
        for g in [&a,&b] {
            assert_eq!(install(g,&[[4096,2*N]]).unwrap(), 2*N);
            let read = |r: usize, off| g[r].read_obj::<u8>(MemoryRegionAddress(off)).unwrap();
            assert_eq!((read(0,0),read(1,0),read(1,2*N)), (7,0,7));
        }
        a[1].write_obj(9u8, MemoryRegionAddress(0)).unwrap();
        assert_eq!(b[1].read_obj::<u8>(MemoryRegionAddress(0)).unwrap(),0);
        let mut buf = [0];
        f.read_exact_at(&mut buf,N).unwrap();
        assert_eq!(buf[0],7);
    }
}
