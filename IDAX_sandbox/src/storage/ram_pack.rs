//! Pack only bytes already fetched from a paused VM. ZERO overrides the parent.
//! Holes keep inheriting it. Neither dirty logging nor discard policy changes.
use super::*;

const PAGE: usize = 4096;
const SECTORS: u64 = PAGE as u64 / ALIGNMENT;

fn pack(
    data: &mut [u8],
    entries: &[SegmentMapping],
    base: u64,
    index: &mut Vec<SegmentMapping>,
) -> usize {
    let (mut src, mut dst) = (0, 0);
    for entry in entries {
        let mut logical = entry.offset();
        while logical < entry.end() {
            // A sector run may split a page. Keep each fragment verbatim.
            let count = (SECTORS - logical % SECTORS).min(entry.end() - logical);
            let bytes = count as usize * ALIGNMENT_USIZE;
            let zero = bytes == PAGE && data[src..src + bytes] == [0; PAGE];
            let physical = base + dst as u64 / ALIGNMENT;
            let prev = index.last_mut().filter(|p| {
                p.end() == logical
                    && p.tag == entry.tag
                    && p.zeroed == zero
                    && p.mend() == physical
                    && p.length() + count as u32 <= Segment::MAX_LENGTH
            });
            if let Some(last) = prev {
                last.segment.length += count as u32;
            } else {
                index.push(SegmentMapping::new(
                    logical,
                    count as u32,
                    physical,
                    zero,
                    entry.tag,
                ));
            }
            if !zero {
                if src != dst {
                    data.copy_within(src..src + bytes, dst);
                }
                dst += bytes;
            }
            src += bytes;
            logical += count;
        }
    }
    debug_assert_eq!(src, data.len());
    dst
}

pub(super) async fn write_chunks(
    layers: &[Arc<dyn VirtualFile>],
    writer: &dyn CompactWriter,
    chunks: Vec<CompactChunk>,
    index: &mut Vec<SegmentMapping>,
) -> Result<u64> {
    let mut offset = HEADER_SIZE;
    for chunk in chunks {
        let mut ready = compact_read_chunk(layers, writer, chunk).await?;
        let kept = pack(
            &mut ready.buffer.as_mut().as_mut()[..ready.len],
            &ready.index,
            offset / ALIGNMENT,
            index,
        );
        if kept != 0 {
            writer.write(ready.buffer, offset, kept).await?;
            offset += kept as u64;
        }
    }
    Ok(offset / ALIGNMENT)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backend::local::LocalFile;
    use crate::lsmt::file::stack::open_files_ro;

    #[tokio::test]
    async fn ram_pack_reopens_two_siblings_with_different_holes_and_zeroes() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let file = |name: &str| -> Result<Arc<dyn VirtualFile>> {
            Ok(Arc::new(LocalFile::new(temp.path().join(name))?))
        };
        let size = 6 * PAGE;
        let input = file("input")?;
        let parent = file("base")?;
        let original = vec![0x3c; size];
        input.write_at(0, &original).await?;
        let range =
            |page: u64, len: u32, zero| SegmentMapping::new(page * 8, len * 8, page * 8, zero, 0);
        compact_to(
            &[input.clone()],
            &[range(0, 6, false)],
            size as u64,
            CommitArgs::new(parent.clone()),
        )
        .await?;
        let mut dirty = vec![0; size];
        dirty[2 * PAGE] = 0x4a;
        dirty[4 * PAGE - 1] = 0x71;
        input.write_at(0, &dirty).await?;
        let left = file("left")?;
        let right = file("right")?;
        for (output, mappings) in [
            (
                left.clone(),
                vec![range(0, 1, true), range(1, 3, false), range(5, 1, false)],
            ),
            (right.clone(), vec![range(4, 1, false)]),
        ] {
            compact_ram_to(
                &[input.clone()],
                &mappings,
                size as u64,
                CommitArgs::new(output),
                true,
            )
            .await?;
        }
        let mut a = dirty.clone();
        a[4 * PAGE..5 * PAGE].fill(0x3c);
        let mut b = original.clone();
        b[4 * PAGE..5 * PAGE].fill(0);
        for (layers, expected) in [
            (vec![parent.clone(), right], b),
            (vec![parent.clone(), left], a),
            (vec![parent], original),
        ] {
            let image = open_files_ro(&layers).await?;
            let actual = image.read_at(0, size).await?;
            assert!(actual.as_ref() == expected.as_slice());
        }
        Ok(())
    }

    #[test]
    fn ram_pack_preserves_holes_partial_pages_and_nonzero_edges() {
        let mut data = vec![0; PAGE * 6];
        data[PAGE] = 1;
        data[4 * PAGE - 1] = 2;
        let input = vec![
            SegmentMapping::new(0, 32, 8, false, 0),
            SegmentMapping::new(40, 7, 40, false, 0),
            SegmentMapping::new(47, 9, 47, false, 0),
        ];
        let mut index = Vec::new();
        let kept = pack(&mut data, &input, 8, &mut index);
        assert_eq!(kept, 3 * PAGE);
        assert_eq!(data[0], 1);
        assert_eq!(data[2 * PAGE - 1], 2);
        assert_eq!(
            index
                .iter()
                .map(|e| (e.offset(), e.length(), e.moffset, e.zeroed))
                .collect::<Vec<_>>(),
            [
                (0, 8, 8, true),
                (8, 8, 8, false),
                (16, 8, 16, true),
                (24, 8, 16, false),
                (40, 8, 24, false),
                (48, 8, 32, true)
            ]
        );
    }

    #[test]
    fn ram_pack_all_zero_is_an_override() {
        let mut out = Vec::new();
        let mut data = vec![0; PAGE * 2];
        let input = [SegmentMapping::new(80, 16, 40, false, 0)];
        assert_eq!(pack(&mut data, &input, 8, &mut out), 0);
        assert_eq!(out, [SegmentMapping::new(80, 16, 8, true, 0)]);
    }
}
