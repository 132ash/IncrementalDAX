//! One isolated, page-aligned hole in the current Hybrid append stream.
//! Only the native service may call these under its exclusive request barrier.
use super::*;
use crate::backend::local::{LateCount, LocalFile};
use std::os::unix::fs::MetadataExt;

const PAGE: u64 = 4096;

impl LSMTFile {
    // A Hybrid mapping normally permits in-place rewrites. Preserve the
    // original physical page even if just one sector of its mapping changes.
    pub(super) fn protect_late(&self, fragment: WriteFragment, start: u64) -> WriteFragment {
        let p = self.late_offset.load(Ordering::Acquire);
        match fragment {
            WriteFragment::InPlace {
                data_offset,
                len,
                phys_offset,
            } if p != 0 && phys_offset < p + PAGE && phys_offset + len as u64 > p => {
                WriteFragment::Append {
                    logical_offset: start + data_offset as u64,
                    data_offset,
                    len,
                }
            }
            other => other,
        }
    }

    pub(crate) async fn late_identity(&self) -> Result<(u64, u64)> {
        ensure!(
            self.file_type == LSMTFileType::HybridReadWrite
                && !self.sealed.load(Ordering::Acquire)
                && self.rw_index_file.is_some(),
            "late binding requires an active Hybrid upper"
        );
        let file = self
            .rw_data_file
            .shared_file()
            .await?
            .context("local Hybrid upper required")?;
        let st = file.metadata()?;
        ensure!(st.is_file() && st.nlink() == 1, "upper is not private");
        Ok((st.dev(), st.ino()))
    }

    pub(crate) fn late_counters(&self, offset: u64) -> Result<[Arc<LateCount>; 2]> {
        let counter = |file: &Arc<dyn VirtualFile>| {
            file.as_any()
                .and_then(|f| f.downcast_ref::<LocalFile>())
                .map(|local| local.late_count.clone())
                .context("unobserved upper file")
        };
        let body = counter(&self.rw_data_file)?;
        body.watch(offset);
        Ok([
            body,
            counter(self.rw_index_file.as_ref().context("no writable index")?)?,
        ])
    }

    pub(crate) async fn late_reserve(&self) -> Result<u64> {
        let _idx = self.index.write().await;
        ensure!(
            self.late_offset.load(Ordering::Acquire) == 0,
            "slot already issued"
        );
        let start = self.data_append_offset()?;
        ensure!(
            start >= HEADER_SIZE && self.rw_data_file.size().await? == start,
            "upper EOF changed"
        );
        let end = start.checked_add(2 * PAGE - 1).context("slot overflow")? & !(PAGE - 1);
        self.rw_data_file.truncate(end).await?;
        self.advance_data_append_offset(start, (end - start) as usize)?;
        self.late_offset.store(end - PAGE, Ordering::Release);
        Ok(end - PAGE)
    }

    pub(crate) async fn late_finish(&self, offset: u64, logical: Option<u64>) -> Result<()> {
        ensure!(
            offset != 0 && self.late_offset.load(Ordering::Acquire) == offset,
            "stale or unknown slot"
        );
        let Some(logical) = logical else {
            // No guest file contents from an abandoned slot in the sealed layer.
            self.rw_data_file.discard(offset, PAGE).await?;
            ensure!(
                self.rw_data_file
                    .read_at(offset, PAGE as usize)
                    .await?
                    .as_ref()
                    == [0; 4096],
                "abandoned slot still contains data"
            );
            return Ok(());
        };
        let size = self.virtual_size.load(Ordering::Acquire);
        ensure!(
            logical.is_multiple_of(PAGE) && logical <= size && size - logical >= PAGE,
            "invalid block"
        );
        let mut idx = self.index.write().await;
        let mut mapping = SegmentMapping::new(logical / ALIGNMENT, 8, offset / ALIGNMENT, false, 0);
        let disk = DiskSegmentMapping::from_memory(&mapping);
        ensure!(disk.to_memory() == mapping, "disk mapping would truncate");
        self.append_index_mapping_generic(&idx, &DirectWrite, disk)
            .await?;
        mapping.tag = self.rw_tag as u8;
        idx.insert(mapping);
        let mut found = Vec::new();
        idx.lookup(mapping.segment, &mut found);
        ensure!(
            found.as_slice() == [mapping],
            "bound sectors failed read-path lookup"
        );
        Ok(())
    }
}
