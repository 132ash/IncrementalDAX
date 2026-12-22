// Earliest cold-parent handoff only. These counters are local to this VMM,
// never part of a snapshot, and distinct from KVM's restore prefault budget.
#[derive(Clone, Copy, Debug, Default, Serialize)]
struct HandoffReads {
    batches: u64,
    ranges: u64,
    bytes: u64,
    skipped: u64,
    failed: u64,
    ns: u64,
}

impl HandoffReads {
    fn submit(
        &mut self,
        base: Option<&Binding>,
        hints: &[Hint],
        mut issue: impl FnMut(u64, u64) -> i32,
    ) {
        const LIMIT: u64 = 4 << 20;
        const CALLS: u64 = 64;
        if self.batches != 0 {
            return;
        }
        self.batches = 1;
        let Some(b) = base else { return };
        if b.index != 0
            || b.generation != 1
            || b.layer != 0
            || b.offset != 0
            || b.file_offset != 0
            || b.length != b.file_size
        {
            return;
        }
        let start = Instant::now();
        for h in hints {
            if h.index != b.index
                || h.generation != b.generation
                || (h.length | h.offset) % PAGE != 0
                || !inside(h.offset, h.length, b.offset, b.length)
            {
                continue;
            }
            let n = if self.ranges == CALLS {
                0
            } else {
                h.length.min(LIMIT - self.bytes)
            };
            self.skipped += h.length - n;
            if n != 0 {
                self.ranges += 1;
                self.bytes += n;
                self.failed += u64::from(issue(h.offset, n) != 0);
            }
        }
        self.ns = start.elapsed().as_nanos() as u64;
    }
}

impl Idax {
    fn read_handoff(&self, hints: &[Hint]) {
        let mut stats = self.host_stats.get();
        if self.mode != PrefaultMode::Ahead
            || self.source_hints
            || !self.cold_parent
            || self.restoring
            || self.source_only_bytes != 0
            || stats.restore.is_some()
        {
            return;
        }
        // prepare_source_batch verified every binding and merged only contiguous
        // intervals. The device lock keeps the matching file mapped until return.
        stats
            .handoff_reads
            .submit(self.state.bindings[0].as_ref(), hints, |offset, n| {
                let addr = (self.base + offset as usize) as *mut libc::c_void;
                // SAFETY: only a page-aligned subrange of this immutable mapping.
                // No EPT installation or change of mapping permissions. On error
                // the guest still faults in the file by the original demand path.
                unsafe { libc::madvise(addr, n as usize, libc::MADV_WILLNEED) }
            });
        self.host_stats.set(stats);
    }
}

#[cfg(test)]
mod standard_handoff {
    use super::*;

    fn base() -> Binding {
        Binding {
            index: 0,
            generation: 1,
            layer: 0,
            offset: 0,
            file_offset: 0,
            device: 1,
            inode: 2,
            length: 8 << 20,
            file_size: 8 << 20,
            refs: 1,
        }
    }
    fn hint(start: u64, pages: u64) -> Hint {
        Hint {
            index: 0,
            generation: 1,
            offset: start * PAGE,
            length: pages * PAGE,
        }
    }
    #[test]
    fn no_gaps_or_retries() {
        let hints = merge_hints(vec![hint(6, 2), hint(0, 3), hint(2, 2), hint(1, 1)]);
        let mut calls = Vec::new();
        let mut s = HandoffReads::default();
        s.submit(Some(&base()), &hints, |p, n| {
            calls.push((p, n));
            -1
        });
        assert_eq!(calls, [(0, 4 * PAGE), (6 * PAGE, 2 * PAGE)]);
        assert_eq!((s.ranges, s.bytes, s.failed), (2, 6 * PAGE, 2));
        s.submit(Some(&base()), &hints, |_, _| panic!("second batch"));
    }
    #[test]
    fn reject_other_sources() {
        for b in [
            Binding { layer: 1, ..base() },
            Binding { index: 1, ..base() },
            Binding {
                file_offset: PAGE,
                ..base()
            },
            Binding {
                offset: PAGE,
                ..base()
            },
            Binding {
                file_size: 16 << 20,
                ..base()
            },
            Binding {
                generation: 2,
                ..base()
            },
        ] {
            HandoffReads::default().submit(Some(&b), &[hint(0, 1)], |_, _| panic!("wrong binding"));
        }
        let bad = [
            Hint {
                index: 1,
                ..hint(0, 1)
            },
            Hint {
                generation: 2,
                ..hint(0, 1)
            },
            hint(2047, 2),
            hint(0, 0),
            Hint {
                offset: 1,
                ..hint(1, 2)
            },
        ];
        HandoffReads::default().submit(Some(&base()), &bad, |_, _| panic!("wrong hint"));
    }
    #[test]
    fn byte_and_call_limits() {
        let mut s = HandoffReads::default();
        s.submit(Some(&base()), &[hint(0, 1), hint(2, 1024)], |_, _| 0);
        assert_eq!((s.ranges, s.bytes, s.skipped), (2, 4 << 20, PAGE));
        let mut t = HandoffReads::default();
        let many: Vec<_> = (0..100).map(|x| hint(2 * x, 1)).collect();
        t.submit(Some(&base()), &many, |_, _| 0);
        assert_eq!((t.ranges, t.bytes, t.skipped), (64, 64 * PAGE, 36 * PAGE));
    }
}
