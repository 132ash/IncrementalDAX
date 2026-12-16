    /// Export on the paused device-event-loop barrier only. Discard history is
    /// a candidate set. Never elide resident or swapped candidates, including
    /// pages reused without a software dirty mark.
    pub(crate) fn append_dirty_ranges(
        &self,
        ranges: &mut Vec<DirtyMemoryRange>,
        kvm_bitmap: &[u64],
        page_size: usize,
        image_offset: u64,
        skipped_zero_pages: &mut u64,
    ) -> Result<(), MemoryError> {
        use std::os::unix::fs::FileExt;
        let pages = self.slice.len() / page_size;
        if kvm_bitmap.len() > pages.div_ceil(64) {
            return Err(MemoryError::DirtyBitmapTooLarge);
        }
        if kvm_bitmap.len() < pages.div_ceil(64) {
            return Err(MemoryError::DirtyBitmapTooSmall);
        }
        if pages % 64 != 0 && kvm_bitmap.last().copied().unwrap_or(0) >> (pages % 64) != 0 {
            return Err(MemoryError::DirtyBitmapTooLarge);
        }
        let base = self.slice.ptr_guard().as_ptr() as u64;
        let candidates = self.discarded.lock().unwrap();
        // Reading pagemap does not populate the PTE (unlike reading memory).
        // In particular, !mincore is insufficient: a swapped private page may
        // contain nonzero data. Any pagemap error disables the zero shortcut.
        let mut ptes = vec![0u8; pages * 8];
        let have_ptes = page_size == 4096 && File::open("/proc/self/pagemap")
            .and_then(|f| f.read_exact_at(&mut ptes, base / page_size as u64 * 8)).is_ok();
        for page in 0..pages {
            let offset = page * page_size;
            let candidate = page_size == 4096 && candidates[self.region_page_offset + page];
            let dirty = kvm_bitmap[page / 64] & (1 << (page % 64)) != 0
                || self.slice.bitmap().dirty_at(offset);
            let pte = u64::from_ne_bytes(ptes[page * 8..page * 8 + 8].try_into().unwrap());
            let absent = have_ptes && pte & (3u64 << 62) == 0;
            // Dirty logs span the generation, including writes before discard.
            // For a private file slot, discard_range can only set the candidate
            // after MAP_FIXED replaced the file with fresh anonymous memory.
            // An empty PTE there faults to zero, never to the parent. Allow
            // only the VMA soft-dirty bit and leave both dirty logs intact.
            let replaced_empty = self.private_file && pte & !(1u64 << 55) == 0;
            let zeroed = candidate && absent && (!dirty || replaced_empty);
            if candidate && !zeroed { *skipped_zero_pages += 1; }
            if !candidate && !dirty { continue; } // HOLE: inherit the parent.
            let hva = base + offset as u64;
            let destination = image_offset + offset as u64;
            if let Some(last) = ranges.last_mut() {
                if last.zeroed == zeroed && last.discarded == candidate && last.image_offset + last.length == destination
                    && last.base_host_virt_addr + last.length == hva {
                    last.length += page_size as u64;
                    continue;
                }
            }
            ranges.push(DirtyMemoryRange { base_host_virt_addr: hva,
                image_offset: destination, length: page_size as u64, zeroed, discarded: candidate });
        }
        Ok(())
    }
