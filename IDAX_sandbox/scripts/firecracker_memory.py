"""Small hooks for explicit ZERO ranges in the existing RAM export format."""


def install(edit, edits, root):
    name='src/vmm/src/vstate/memory.rs'
    edit(name,'pub struct DirtyMemoryRange {','''pub struct DirtyMemoryRange {
    /// Explicit zero override, distinct from an omitted parent-inheriting page.
    #[serde(default)]
    pub zeroed: bool,
    /// Diagnostic provenance only; never sufficient to select ZERO.
    #[serde(default)]
    pub discarded: bool,''')
    edit(name,'pub struct DirtyMemoryRanges {','''pub struct DirtyMemoryRanges {
    /// Discard candidates saved normally because zero was not proven safe.
    #[serde(default)]
    pub skipped_zero_pages: u64,''')
    edit(name,'    pub plugged: Mutex<BitVec>,','''    pub plugged: Mutex<BitVec>,
    /// Successful anonymous discard candidates, checked again after pause.
    discarded: Mutex<BitVec>,''')
    edit(name,"pub struct GuestMemorySlot<'a> {","""pub struct GuestMemorySlot<'a> {
    discarded: &'a Mutex<BitVec>,
    private_file: bool,
    region_page_offset: usize,""")
    text=edits[name]
    begin=text.index('    /// Appends dirty ranges for this slot')
    end=text.index('    /// Dumps the dirty pages in this slot',begin)
    edit(name,text[begin:end],(root/'src/firecracker/dirty_ranges.inc').read_text()+'\n')
    # Initialize before moving region into each constructor.
    for anchor in ('        GuestRegionMmapExt {\n            inner: region,\n            region_type: GuestRegionType::Dram,',
                   '        GuestRegionMmapExt {\n            inner: region,\n            region_type: GuestRegionType::Hotpluggable,',
                   '        Ok(GuestRegionMmapExt {\n            inner: region,'):
        edit(name,anchor,anchor.replace('            inner: region,','            discarded: Mutex::new(BitVec::repeat(false, region.len() as usize / 4096)),\n            inner: region,'))
    edit(name,'        GuestMemorySlot {\n            slot,','''        GuestMemorySlot {
            discarded: &self.discarded,
            private_file: self.inner.file_offset().is_some() && self.inner.flags() & libc::MAP_PRIVATE != 0,
            region_page_offset: offset as usize / 4096,
            slot,''')
    edit(name,'        match (self.inner.file_offset(), self.inner.flags()) {','''        let anonymous = self.inner.file_offset().is_none() || self.inner.flags() & libc::MAP_PRIVATE != 0;
        let result = match (self.inner.file_offset(), self.inner.flags()) {''')
    edit(name,'''        }
    }
}

impl Deref for GuestRegionMmapExt''','''        };
        if result.is_ok() && anonymous && caddr.raw_value() % 4096 == 0 && len % 4096 == 0 {
            let first = caddr.raw_value() as usize / 4096;
            self.discarded.lock().unwrap()[first..first + len / 4096].fill(true);
        }
        result
    }
}

impl Deref for GuestRegionMmapExt''')
    edit(name,'        let mut image_offset = 0u64;','        let mut image_offset = 0u64;\n        let mut skipped_zero_pages = 0;')
    edit(name,'mem_slot.append_dirty_ranges(&mut ranges, kvm_bitmap, page_size, image_offset)?;',
         'mem_slot.append_dirty_ranges(&mut ranges, kvm_bitmap, page_size, image_offset, &mut skipped_zero_pages)?;')
    edit(name,'        Ok(DirtyMemoryRanges {\n            page_size,','        Ok(DirtyMemoryRanges {\n            skipped_zero_pages,\n            page_size,')
    edit('src/vmm/src/rpc_interface.rs',
         '        let ranges = locked_vmm.vm.get_dirty_memory_ranges_preserve()?;',
         '''        if locked_vmm.instance_info.state != crate::vmm_config::instance_info::VmState::Paused {
            return Err(VmmActionError::NotSupported("RAM export requires the paused device barrier".into()));
        }
        let ranges = locked_vmm.vm.get_dirty_memory_ranges_preserve()?;''')
    # Regression is about semantics: a discarded page reused by a raw DMA write
    # (without a software dirty mark) must be preserved, not turned into ZERO.
    edit(name,'    fn test_store_dirty_bitmap() {','''    fn test_discarded_zero_and_untracked_reuse() {
        let page_size = get_page_size().unwrap();
        let mem = into_region_ext(anonymous([(GuestAddress(0), page_size * 3)].into_iter(), true, HugePageConfig::None).unwrap());
        mem.discard_range(GuestAddress(0), page_size * 3).unwrap();
        let address = mem.get_host_address(GuestAddress(page_size as u64)).unwrap();
        unsafe { std::ptr::write_volatile(address, 91); }
        mem.write_slice(&[73], GuestAddress((page_size * 2) as u64)).unwrap();
        let dirty = HashMap::from([(0, vec![0])]);
        let ranges = mem.dirty_memory_ranges(&dirty, page_size).unwrap();
        assert_eq!(ranges.ranges.len(), 2);
        assert!(ranges.ranges[0].zeroed);
        assert_eq!(ranges.ranges[0].length, page_size as u64);
        assert!(!ranges.ranges[1].zeroed);
        assert_eq!(ranges.ranges[1].image_offset, page_size as u64);
        assert_eq!(ranges.ranges[1].length, (page_size * 2) as u64);
        assert_eq!(ranges.skipped_zero_pages, 2);
    }

    #[test]
    fn test_discarded_stale_dirty_and_private_reuse() {
        let size = get_page_size().unwrap();
        let mut file = TempFile::new().unwrap().into_file();
        let mut child = vec![0x55u8; 5 * size];
        file.write_all(&child).unwrap();
        let mem = into_region_ext(snapshot_file(
            file, std::iter::once((GuestAddress(0), child.len())), true,
        ).unwrap());
        // A software mark and a KVM mark both predate the discard.
        mem.write_slice(&[19], GuestAddress(0)).unwrap();
        let dirty = HashMap::from([(0, vec![0b0010])]);
        mem.discard_range(GuestAddress(0), size * 4).unwrap();
        // Reuse two pages, one via untracked DMA to its last byte.
        let tail = GuestAddress((3 * size - 1) as u64);
        let ptr = mem.get_host_address(tail).unwrap();
        // SAFETY: the address is inside the live mapping, with no concurrent accesses.
        unsafe { std::ptr::write_volatile(ptr, 91); }
        mem.write_slice(&[73], GuestAddress((3 * size) as u64)).unwrap();
        let exported = mem.dirty_memory_ranges(&dirty, size).unwrap();
        assert_eq!(exported.skipped_zero_pages, 2);
        assert_eq!(exported.ranges.len(), 2);
        assert!(exported.ranges[0].zeroed);
        assert_eq!(exported.ranges[0].length, (2 * size) as u64);
        assert!(!exported.ranges[1].zeroed);
        assert_eq!(exported.ranges[1].length, (2 * size) as u64);
        // Re-export without resuming. Verification must not fault the pages in.
        assert_eq!(mem.dirty_memory_ranges(&dirty, size).unwrap().ranges, exported.ranges);
        // Replay ZERO and DATA over the nonzero parent. Page five is a HOLE.
        for r in exported.ranges {
            let start = r.image_offset as usize;
            let dst = &mut child[start..start + r.length as usize];
            if r.zeroed {
                dst.fill(0);
            } else {
                mem.read_slice(dst, GuestAddress(r.image_offset)).unwrap();
            }
        }
        let mut expected = vec![0u8; 5 * size];
        expected[3 * size - 1] = 91;
        expected[3 * size] = 73;
        expected[4 * size..].fill(0x55);
        assert_eq!(child, expected);
    }

    #[test]
    fn test_discarded_dirty_without_file_replacement() {
        let size = get_page_size().unwrap();
        let mem = into_region_ext(anonymous(
            [(GuestAddress(0), size)].into_iter(), true, HugePageConfig::None,
        ).unwrap());
        mem.discard_range(GuestAddress(0), size).unwrap();
        let exported = mem.dirty_memory_ranges(&HashMap::from([(0, vec![1])]), size).unwrap();
        assert_eq!(exported.skipped_zero_pages, 1);
        assert!(!exported.ranges[0].zeroed);
    }

    #[test]
    fn test_store_dirty_bitmap() {''')
