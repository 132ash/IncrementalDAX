// One transient bitmap per Hybrid upper, protected by the ComboIndex write
// lock. The index on disk is always authoritative. A free bit describes a
// physical page skipped by *this* stream, never a gap inferred from the index.
const PAGE: u64 = 4096;
const MIN_RUN: u64 = 16;
const LIMIT: u64 = u128::BITS as u64;

pub(crate) struct Stream {
    eof: u64,
    next: u64,
    run: u64,
    first: u64,
    free: u128,
    // Include holes abandoned by previous streams. Only filling a live bit
    // refunds credit. This bounds extra file length even for adversarial IO.
    credit: u64,
}

impl Stream {
    pub(crate) fn empty() -> Self {
        Self {
            eof: PAGE,
            next: 0,
            run: 0,
            first: 0,
            free: 0,
            credit: LIMIT,
        }
    }

    pub(crate) fn interrupt(&mut self) {
        self.run = 0;
        self.free = 0;
    }

    fn bits(&mut self, start: u64, pages: u64) -> Option<u128> {
        // Normalize after prefix fills. The anchor is a logical page number.
        if self.free == 0 {
            self.first = start;
        } else {
            let trim = self.free.trailing_zeros();
            self.first += u64::from(trim);
            self.free >>= trim;
        }
        let shift = start.checked_sub(self.first)?;
        if !(1..=LIMIT).contains(&pages) || shift > LIMIT - pages {
            return None;
        }
        Some((u128::MAX >> (LIMIT - pages)) << shift)
    }

    fn choose(&mut self, logical: u64, len: u64) -> Option<u64> {
        let end = logical.checked_add(len)?;
        let aligned = (logical | len | self.eof).is_multiple_of(PAGE);
        let pages = len / PAGE;
        let mut offset = self.eof;
        if aligned && self.run != 0 && logical == self.next {
            self.run += pages;
        } else if aligned && self.run >= MIN_RUN && logical > self.next {
            let gap = logical - self.next;
            let skip = gap / PAGE;
            if let Some(mask) = self
                .bits(self.next / PAGE, skip)
                .filter(|_| skip <= self.credit)
            {
                // The single extending payload write creates these holes.
                // Nothing in the skipped range is published by this request.
                self.free |= mask;
                self.credit -= skip;
                offset = offset.checked_add(gap)?;
            } else {
                self.interrupt();
                self.run = pages;
            }
        } else {
            if aligned && self.free != 0 && end <= self.next {
                if let Some(mask) = self.bits(logical / PAGE, pages) {
                    if self.free & mask == mask {
                        self.free &= !mask;
                        self.credit += pages;
                        // Same logical/physical delta as the current append run.
                        // This write cannot extend EOF.
                        return self.eof.checked_sub(self.next - logical);
                    }
                }
            }
            self.interrupt();
            if aligned {
                self.run = pages;
            }
        }
        self.next = end;
        self.eof = offset.checked_add(len)?;
        Some(offset)
    }
}

// Return physical destination and bytes by which to advance the old cursor.
// Take the entire Option out of the index before any await. Errors and
// cancellation then leave placement disabled rather than reviving stale bits.
pub(crate) fn place(
    state: &mut Option<Stream>,
    cursor: u64,
    logical: u64,
    len: usize,
) -> (u64, usize) {
    if let Some(s) = state.as_mut() {
        if s.eof == cursor && len != 0 {
            if let Some(offset) = s.choose(logical, len as u64) {
                if let Ok(advance) = usize::try_from(s.eof - cursor) {
                    return (offset, advance);
                }
            }
        }
        *state = None;
    }
    (cursor, len)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn append(s: &mut Option<Stream>, cursor: &mut u64, first: u64, pages: u64) -> u64 {
        let (p, n) = place(s, *cursor, first * PAGE, (pages * PAGE) as usize);
        *cursor += n as u64;
        p / PAGE
    }

    #[test]
    fn placement_short_streams_and_bounds() {
        let mut s = Some(Stream::empty());
        let mut eof = PAGE;
        for i in 0..15 {
            assert_eq!(append(&mut s, &mut eof, i, 1), i + 1);
        }
        assert_eq!(append(&mut s, &mut eof, 18, 16), 16);
        assert_eq!(append(&mut s, &mut eof, 34 + 129, 16), 32);
        assert_eq!(append(&mut s, &mut eof, 179 + 128, 1), 176);
        // All 128 skipped pages are still charged. A new gap cannot grow the layer.
        assert_eq!(append(&mut s, &mut eof, 309, 16), 177);
        assert_eq!(append(&mut s, &mut eof, 326, 1), 193);
        eof += PAGE;
        assert_eq!(append(&mut s, &mut eof, 179, 1), 195);
        assert!(s.is_none());
    }

    #[test]
    fn placement_no_double_use_or_partial_overlap() {
        let mut s = Some(Stream::empty());
        let mut eof = PAGE;
        assert_eq!(append(&mut s, &mut eof, 0, 16), 1);
        assert_eq!(append(&mut s, &mut eof, 144, 1), 145);
        assert_eq!(append(&mut s, &mut eof, 143, 1), 144);
        assert_eq!(append(&mut s, &mut eof, 16, 64), 17);
        assert_eq!(append(&mut s, &mut eof, 78, 5), 146);
        assert_eq!(append(&mut s, &mut eof, 143, 1), 151);
        assert_eq!(place(&mut s, eof, 81 * PAGE, 512), (eof, 512));
        // A cancelled or failed I/O drops the local copy before publication.
        drop(s.take());
        assert_eq!(append(&mut s, &mut eof, 81, 1), 152);
        assert!(s.is_none());
    }

    #[test]
    fn placement_bounded_randomized_append_sequence() {
        let mut s = Some(Stream::empty());
        let mut eof = PAGE;
        let mut written = std::collections::BTreeSet::new();
        let mut seed = 71u64;
        for i in 0..12_000 {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1);
            let p = if i % 67 < 33 { i } else { i + (seed >> 59) };
            let off = append(&mut s, &mut eof, p, 1);
            assert!(off >= 1 && written.insert(off));
            assert!(eof / PAGE <= 1 + written.len() as u64 + LIMIT);
        }
    }
}

// Native integration against the *patched* OverlayBD dependency.
#[cfg(test)]
#[test]
fn placement_hybrid_seal_and_reopen() -> anyhow::Result<()> {
    use super::*;
    runtime().block_on(async {
        let tmp = tempfile::tempdir()?;
        let dir = tmp.path();
        let size = 4 << 20;
        let root = SharedIndex::build(&dir.join("root.json"), size, vec![], &[])?;
        let f = image(dir, size as usize, Some(&root.path)).await?;
        let mut expected = vec![0; size as usize];
        let mut writes = vec![(0, 111), (117, 1), (119, 1), (123, 2)];
        writes.extend((129..=167).step_by(3).map(|i| (i, 1)));
        writes.push((167, 1));
        for (first, count) in writes {
            let r = first * 4096..(first + count) * 4096;
            expected[r.clone()].fill(first as u8 + 1);
            f.write_at(r.start as u64, &expected[r]).await?;
        }
        assert_eq!(f.read_at(0, expected.len()).await?.as_ref(), &expected);
        let mut i = 0;
        while i < 168 {
            if expected[i * 4096] != 0 {
                i += 1;
                continue;
            }
            let first = i;
            while i < 168 && expected[i * 4096] == 0 {
                i += 1;
            }
            let r = first * 4096..i * 4096;
            expected[r.clone()].fill(47);
            f.write_at(r.start as u64, &expected[r]).await?;
        }
        let (_, mappings) = f.native_index_state().await?;
        assert!(!mappings.is_empty());
        assert!(mappings
            .iter()
            .all(|m| !m.zeroed && m.moffset == m.offset() + 8));
        assert_eq!(fs::metadata(dir.join("upper.data"))?.len(), 169 * 4096);
        f.write_at(112 * 4096 + 512, &[77; 512]).await?;
        expected[112 * 4096 + 512..112 * 4096 + 1024].fill(77);
        f.discard(114 * 4096, 4096).await?;
        expected[114 * 4096..115 * 4096].fill(0);
        f.write_at(115 * 4096, &[55; 4096]).await?;
        expected[115 * 4096..116 * 4096].fill(55);
        f.sync().await?;
        drop(f);
        let service = ImageService::from_config_path(dir.join("global.json")).await?;
        let path = dir.join("image.json");
        let reopened = service.create_image_file(&path).await?;
        assert_eq!(
            reopened.read_at(0, expected.len()).await?.as_ref(),
            &expected
        );
        let sealed = reopened.native_snapshot(&path).await?;
        assert_eq!(sealed.payload_copy_bytes, 0);
        let (index, _) = reopened.native_index_state().await?;
        compare(&index, &expected).await?;
        reopened.write_at(0, &[91; 4096]).await?;
        compare(&index, &expected).await?;
        Ok(())
    })
}
