//! Full-page OverlayBD upper, independent of guest memory and VMM bindings.
//!
//! The exclusive owner serializes writes, receipts, fences and sealing. Hybrid
//! LSMT keeps a page's payload slot stable across rewrites. No content digest,
//! body export, lower-index merge or lower-file reopen is needed to seal.
use crate::{
    durable::{read_json, sync_dir, write_json, Lock},
    PAGE_SIZE,
};
use anyhow::{ensure, Context, Result};
use overlaybd::{
    backend::local::LocalFile,
    index::{LogIndex, Segment},
    index_file::{create_file_rw, open_file_rw, LSMTFile, LSMTReadOnlyFile, LayerInfo, RwLayout},
    virtual_file::VirtualFile,
};
use serde::{Deserialize, Serialize};
use std::{
    collections::{btree_map::Entry, BTreeMap, BTreeSet},
    fs::{self, File, OpenOptions},
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::Arc,
    time::Instant,
};

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UpperIdentity {
    pub owner: String,
    pub epoch: u64,
    pub device: u64,
    pub inode: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Receipt {
    pub identity: UpperIdentity,
    pub logical: u64,
    pub allocation_generation: u64,
    pub sequence: u64,
    /// None is an explicit ZERO override, never a hole falling through lower.
    pub offset: Option<u64>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Fence {
    pub identity: UpperIdentity,
    pub sequence: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct State {
    version: u32,
    identity: UpperIdentity,
    length: u64,
    sequence: u64,
    pages: BTreeMap<u64, Receipt>,
    /// Set durably before seal starts. An interrupted seal can only go forward.
    seal_eof: Option<u64>,
}

#[derive(Serialize, Deserialize)]
struct LayoutDelta {
    identity: UpperIdentity,
    sequence: u64,
    pages: Vec<Receipt>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct SealedUpper {
    pub path: PathBuf,
    pub fence: Fence,
    pub pages: Vec<Receipt>,
    pub body_copy_bytes: u64,
    pub index_trailer_bytes: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SealStop {
    Intent,
    Trailer,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct FlushStats {
    pub calls: u64,
    pub clean: u64,
    pub storage_sync_ns: u64,
    pub metadata_sync_ns: u64,
}

pub struct OverlayUpper {
    directory: PathBuf,
    file: Option<LSMTFile>,
    /// The same payload handle owned by LSMT. Existing nonzero slots can be
    /// overwritten without rebuilding an unchanged logical mapping.
    payload: Option<Arc<LocalFile>>,
    state: State,
    /// Coalesced bounded delivery queue; the epoch delta survives draining it.
    pending: BTreeMap<u64, Receipt>,
    /// One entry per latest receipt, independent of repeated-write count.
    receipt_order: BTreeSet<(u64, u64)>,
    capacity: usize,
    durable_sequence: u64,
    fence_valid: bool,
    /// Stable-slot rewrites change the fence, not the persistent page layout.
    layout_dirty: bool,
    layout_updates: BTreeSet<u64>,
    layout_log_records: usize,
    layout_log_files: usize,
    failed: bool,
    flush_stats: FlushStats,
    _owner: Lock,
}

impl OverlayUpper {
    pub async fn create(
        directory: impl AsRef<Path>,
        owner: &str,
        epoch: u64,
        length: u64,
        queue_capacity: usize,
    ) -> Result<Self> {
        ensure!(
            length > 0 && length % PAGE_SIZE == 0 && length / 512 <= u32::MAX as u64,
            "invalid device length"
        );
        ensure!(
            !owner.is_empty() && epoch > 0 && queue_capacity > 0,
            "invalid owner/epoch/budget"
        );
        fs::create_dir(directory.as_ref())?;
        let directory = fs::canonicalize(directory)?;
        let lock = Lock::try_exclusive(&directory.join("owner.lock"))?.context("upper busy")?;
        let data = Arc::new(LocalFile::new(directory.join("upper.data"))?);
        let index = Arc::new(LocalFile::new(directory.join("upper.index"))?);
        let mut info = LayerInfo::new(data.clone(), Some(index), length);
        info.rw_layout = RwLayout::HybridLogStructured;
        let file = create_file_rw(info).await?;
        let meta = fs::metadata(directory.join("upper.data"))?;
        let state = State {
            version: 2,
            identity: UpperIdentity {
                owner: owner.into(),
                epoch,
                device: meta.dev(),
                inode: meta.ino(),
            },
            length,
            sequence: 0,
            pages: BTreeMap::new(),
            seal_eof: None,
        };
        let mut upper = Self {
            directory,
            file: Some(file),
            payload: Some(data),
            state,
            pending: BTreeMap::new(),
            receipt_order: BTreeSet::new(),
            capacity: queue_capacity,
            durable_sequence: 0,
            fence_valid: false,
            layout_dirty: true,
            layout_updates: BTreeSet::new(),
            layout_log_records: 0,
            layout_log_files: 0,
            failed: false,
            flush_stats: FlushStats::default(),
            _owner: lock,
        };
        upper.flush().await?;
        sync_dir(upper.directory.parent().unwrap())?;
        Ok(upper)
    }

    pub fn path(&self) -> PathBuf {
        self.directory.join("upper.data")
    }
    pub fn identity(&self) -> &UpperIdentity {
        &self.state.identity
    }
    pub fn length(&self) -> u64 {
        self.state.length
    }
    pub fn delta(&self) -> Vec<Receipt> {
        self.state.pages.values().cloned().collect()
    }
    pub fn sequence(&self) -> u64 {
        self.state.sequence
    }
    pub fn receipt_count(&self) -> usize {
        self.state.pages.len()
    }
    pub fn flush_stats(&self) -> &FlushStats {
        &self.flush_stats
    }
    /// Return coalesced changes after a watermark without scanning the epoch.
    /// A process/epoch cursor is checked by the control protocol before use.
    pub fn delta_since(&self, sequence: u64) -> Result<Vec<Receipt>> {
        ensure!(
            sequence <= self.sequence(),
            "receipt cursor exceeds current sequence"
        );
        Ok(self
            .receipt_order
            .range((
                std::ops::Bound::Excluded((sequence, u64::MAX)),
                std::ops::Bound::Unbounded,
            ))
            .map(|(_, logical)| self.state.pages[logical].clone())
            .collect())
    }

    fn writable(&self) -> Result<&LSMTFile> {
        ensure!(
            !self.failed && self.state.seal_eof.is_none(),
            "upper requires forward recovery"
        );
        self.file.as_ref().context("writer closed")
    }

    /// The caller owns `&mut self` through physical I/O and receipt creation.
    /// An older write cannot run after a newer write to the same stable slot.
    pub async fn write_page(
        &mut self,
        identity: &UpperIdentity,
        logical: u64,
        bytes: &[u8],
    ) -> Result<Receipt> {
        ensure!(bytes.len() == PAGE_SIZE as usize, "write must be one page");
        Ok(self.write_pages(identity, logical, bytes).await?.remove(0))
    }

    /// Submit a contiguous device range with one I/O per DATA/ZERO run.
    /// Receipts and stable-slot generations remain page granular. Validate
    /// the complete queue reservation before changing any payload bytes.
    pub async fn write_pages(
        &mut self,
        identity: &UpperIdentity,
        logical: u64,
        bytes: &[u8],
    ) -> Result<Vec<Receipt>> {
        ensure!(identity == self.identity(), "stale upper identity");
        self.write_pages_inner(logical, bytes, true).await
    }

    /// NBD completion is delivered over the block protocol. Its control reader
    /// consumes the epoch's coalesced receipt index through `delta_since`, so
    /// there is no second per-request receipt queue to populate and drain.
    pub async fn write_pages_coalesced(
        &mut self,
        logical: u64,
        bytes: &[u8],
    ) -> Result<()> {
        self.write_pages_inner(logical, bytes, false).await?;
        Ok(())
    }

    async fn write_pages_inner(
        &mut self,
        logical: u64,
        bytes: &[u8],
        enqueue: bool,
    ) -> Result<Vec<Receipt>> {
        ensure!(
            logical % PAGE_SIZE == 0
                && logical < self.state.length
                && !bytes.is_empty()
                && bytes.len() % PAGE_SIZE as usize == 0
                && bytes.len() as u64 <= self.state.length - logical,
            "write must contain complete aligned device pages"
        );
        let pages = bytes.len() / PAGE_SIZE as usize;
        let new_receipts = (0..if enqueue { pages } else { 0 })
            .filter(|n| {
                !self
                    .pending
                    .contains_key(&(logical + *n as u64 * PAGE_SIZE))
            })
            .count();
        ensure!(
            new_receipts <= self.capacity - self.pending.len(),
            "receipt queue full; drain before submitting more pages"
        );
        self.state
            .sequence
            .checked_add(pages as u64)
            .context("sequence exhausted")?;
        let stable_offsets: Option<Vec<Option<u64>>> = bytes
            .chunks_exact(PAGE_SIZE as usize)
            .enumerate()
            .map(|(n, page)| {
                if page.iter().all(|b| *b == 0) {
                    None
                } else {
                    Some(Some(self.state.pages.get(&(logical + n as u64 * PAGE_SIZE))?.offset?))
                }
            })
            .collect();
        let result: Result<Vec<Option<u64>>> = async {
            let file = self.writable()?;
            if let Some(offsets) = stable_offsets {
                let payload = self.payload.as_ref().context("payload closed")?;
                let mut first = 0;
                while first < pages {
                    let mut end = first + 1;
                    while end < pages && offsets[end] == Some(offsets[end - 1].unwrap() + PAGE_SIZE) {
                        end += 1;
                    }
                    let data = &bytes[first * PAGE_SIZE as usize..end * PAGE_SIZE as usize];
                    ensure!(payload.write_at_sync_pwrite(offsets[first].unwrap(), data)? == data.len(),
                            "short stable-slot write");
                    first = end;
                }
                return Ok(offsets);
            }
            let zero: Vec<_> = bytes.chunks_exact(PAGE_SIZE as usize)
                .map(|p| p.iter().all(|b| *b == 0)).collect();
            let mut first = 0;
            while first < pages {
                let mut end = first + 1;
                while end < pages && zero[end] == zero[first] {
                    end += 1;
                }
                let offset = logical + first as u64 * PAGE_SIZE;
                let length = (end - first) * PAGE_SIZE as usize;
                if zero[first] {
                    file.discard_range(offset, length as u64).await?;
                } else {
                    let payload = &bytes[first * PAGE_SIZE as usize..end * PAGE_SIZE as usize];
                    ensure!(
                        file.write_at(offset, payload).await? == length,
                        "short OverlayBD range write"
                    );
                }
                first = end;
            }
            let index = file.index();
            let index = index.read().await;
            let mut offsets = Vec::with_capacity(pages);
            let mut mappings = Vec::new();
            for n in 0..pages {
                mappings.clear();
                index.upper.lookup(
                    Segment::new((logical + n as u64 * PAGE_SIZE) / 512, 8),
                    &mut mappings,
                );
                ensure!(
                    mappings.len() == 1
                        && mappings[0].length() == 8
                        && (mappings[0].zeroed || mappings[0].moffset % 8 == 0),
                    "fragmented runtime page"
                );
                offsets.push((!mappings[0].zeroed).then_some(mappings[0].moffset * 512));
            }
            Ok(offsets)
        }
        .await;
        let offsets = match result {
            Ok(offsets) => offsets,
            Err(error) => {
                self.failed = true;
                return Err(error);
            }
        };
        let mut receipts = Vec::with_capacity(if enqueue { pages } else { 0 });
        for (n, offset) in offsets.into_iter().enumerate() {
            let logical = logical + n as u64 * PAGE_SIZE;
            self.state.sequence += 1;
            let receipt = match self.state.pages.entry(logical) {
                Entry::Occupied(entry) => {
                    let receipt = entry.into_mut();
                    self.receipt_order.remove(&(receipt.sequence, logical));
                    if receipt.offset != offset {
                        receipt.allocation_generation = match receipt.allocation_generation.checked_add(1) {
                            Some(generation) => generation,
                            None => {
                                self.failed = true;
                                anyhow::bail!("allocation generation exhausted");
                            }
                        };
                        receipt.offset = offset;
                        self.layout_updates.insert(logical);
                    }
                    receipt.sequence = self.state.sequence;
                    receipt
                }
                Entry::Vacant(entry) => {
                    self.layout_updates.insert(logical);
                    entry.insert(Receipt {
                        identity: self.state.identity.clone(),
                        logical,
                        allocation_generation: 1,
                        sequence: self.state.sequence,
                        offset,
                    })
                }
            };
            self.receipt_order.insert((receipt.sequence, logical));
            if enqueue {
                self.pending.insert(logical, receipt.clone());
                receipts.push(receipt.clone());
            } else if let Some(queued) = self.pending.get_mut(&logical) {
                // Mixing delivery modes must not leave an older queued receipt
                // behind a newer coalesced write to the same logical page.
                *queued = receipt.clone();
            }
        }
        Ok(receipts)
    }

    pub fn drain(&mut self, limit: usize) -> Vec<Receipt> {
        let keys: Vec<_> = self.pending.keys().take(limit).copied().collect();
        keys.into_iter()
            .map(|key| self.pending.remove(&key).unwrap())
            .collect()
    }

    pub async fn read(&self, logical: u64, length: usize) -> Result<Vec<u8>> {
        ensure!(
            logical <= self.length() && length as u64 <= self.length() - logical,
            "read exceeds device"
        );
        Ok(self.writable()?.read_at(logical, length).await?.to_vec())
    }

    /// Both the OverlayBD data and recovery index precede the durable fence.
    pub async fn flush(&mut self) -> Result<Fence> {
        self.writable()?;
        self.flush_stats.calls += 1;
        if self.fence_valid && self.durable_sequence == self.sequence() {
            self.flush_stats.clean += 1;
            return Ok(Fence {
                identity: self.identity().clone(),
                sequence: self.sequence(),
            });
        }
        let start = Instant::now();
        let result = self.writable()?.sync().await;
        self.flush_stats.storage_sync_ns += start.elapsed().as_nanos() as u64;
        if let Err(error) = result {
            self.failed = true;
            return Err(error);
        }
        let start = Instant::now();
        if self.layout_dirty || self.layout_log_files >= 64 ||
            self.layout_log_records + self.layout_updates.len() >= self.state.pages.len().max(256) {
            write_json(&self.directory.join("state.json"), &self.state)?;
            // The atomic snapshot is durable before old deltas are removed.
            // Recovery ignores leftover deltas at/below its sequence.
            for (_, path) in layout_deltas(&self.directory)? {
                fs::remove_file(path)?;
            }
            self.layout_updates.clear();
            self.layout_log_records = 0;
            self.layout_log_files = 0;
            self.layout_dirty = false;
        } else if !self.layout_updates.is_empty() {
            let delta = LayoutDelta {
                identity: self.identity().clone(),
                sequence: self.sequence(),
                pages: self.layout_updates.iter().map(|key| self.state.pages[key].clone()).collect(),
            };
            write_json(&self.directory.join(format!("layout-{:020}.json", self.sequence())), &delta)?;
            self.layout_log_records += self.layout_updates.len();
            self.layout_log_files += 1;
            self.layout_updates.clear();
        } else {
            // Data and index are already durable. Atomic replacement of this
            // small fence preserves the restart watermark without serializing
            // every unchanged page. A newer full state supersedes an old fence.
            write_json(&self.directory.join("fence.json"), &Fence {
                identity: self.identity().clone(),
                sequence: self.sequence(),
            })?;
        }
        self.durable_sequence = self.sequence();
        self.fence_valid = true;
        self.flush_stats.metadata_sync_ns += start.elapsed().as_nanos() as u64;
        Ok(Fence {
            identity: self.identity().clone(),
            sequence: self.durable_sequence,
        })
    }

    pub async fn seal(&mut self, fence: &Fence, stop: Option<SealStop>) -> Result<SealedUpper> {
        self.writable()?;
        ensure!(
            fence.identity == *self.identity()
                && fence.sequence == self.sequence()
                && fence.sequence == self.durable_sequence,
            "seal requires the final durable fence"
        );
        self.state.seal_eof = Some(fs::metadata(self.path())?.len());
        // Mark terminal in memory before publication: a directory fsync error
        // must never reopen the writer after an ambiguous intent publication.
        write_json(&self.directory.join("state.json"), &self.state)?;
        if stop == Some(SealStop::Intent) {
            anyhow::bail!("injected seal intent stop");
        }
        let file = self.file.take().context("writer closed")?;
        file.close_seal().await?;
        file.sync().await?;
        drop(file); // includes every RW descriptor held inside OverlayBD
        self.payload.take();
        if stop == Some(SealStop::Trailer) {
            anyhow::bail!("injected seal trailer stop");
        }
        finish_seal(&self.directory, &self.state).await
    }

    /// Active recovery is explicitly separate from normal checkpoint work.
    pub async fn reopen(directory: impl AsRef<Path>, queue_capacity: usize) -> Result<Self> {
        ensure!(queue_capacity > 0, "invalid queue capacity");
        let directory = fs::canonicalize(directory)?;
        let lock = Lock::try_exclusive(&directory.join("owner.lock"))?.context("upper busy")?;
        let mut state: State = read_json(&directory.join("state.json"))?;
        validate_identity(&directory, &state)?;
        for (sequence, path) in layout_deltas(&directory)? {
            if sequence <= state.sequence {
                continue;
            }
            let delta: LayoutDelta = read_json(&path)?;
            ensure!(delta.identity == state.identity && delta.sequence == sequence,
                    "layout delta identity/sequence changed");
            for receipt in delta.pages {
                ensure!(receipt.identity == state.identity && receipt.sequence <= sequence &&
                        receipt.logical < state.length && receipt.logical % PAGE_SIZE == 0 &&
                        receipt.offset.is_none_or(|o| o % PAGE_SIZE == 0), "invalid layout delta");
                state.pages.insert(receipt.logical, receipt);
            }
            state.sequence = sequence;
        }
        let fence_path = directory.join("fence.json");
        if fence_path.exists() {
            let fence: Fence = read_json(&fence_path)?;
            ensure!(fence.identity == state.identity, "durable fence identity changed");
            state.sequence = state.sequence.max(fence.sequence);
        }
        ensure!(
            state.seal_eof.is_none(),
            "seal intent exists; forward recovery required"
        );
        state.version = 2;
        let (file, payload) = open_writer(&directory).await?;
        // Recovery scans the active index once, including writes that reached
        // disk after the last acknowledged fence. They are not advertised as
        // durable until flush succeeds again.
        let index = file.index();
        let mappings = index.read().await.upper.dump();
        // A process restart invalidates earlier completion watermarks even for
        // in-place writes whose allocation did not change.
        state.sequence = state
            .sequence
            .checked_add(1)
            .context("sequence exhausted")?;
        for receipt in state.pages.values_mut() {
            receipt.sequence = state.sequence;
        }
        for mapping in mappings {
            ensure!(
                mapping.offset() % 8 == 0
                    && mapping.length() % 8 == 0
                    && (mapping.zeroed || mapping.moffset % 8 == 0),
                "invalid runtime index"
            );
            for sector in (mapping.offset()..mapping.end()).step_by(8) {
                let logical = sector * 512;
                ensure!(logical < state.length, "mapping exceeds device");
                let offset = (!mapping.zeroed)
                    .then_some((mapping.moffset + sector - mapping.offset()) * 512);
                if state.pages.get(&logical).is_none_or(|p| p.offset != offset) {
                    state.sequence = state
                        .sequence
                        .checked_add(1)
                        .context("sequence exhausted")?;
                    let generation = state
                        .pages
                        .get(&logical)
                        .map_or(1, |p| p.allocation_generation + 1);
                    state.pages.insert(
                        logical,
                        Receipt {
                            identity: state.identity.clone(),
                            logical,
                            allocation_generation: generation,
                            sequence: state.sequence,
                            offset,
                        },
                    );
                }
            }
        }
        Ok(Self {
            directory,
            file: Some(file),
            payload: Some(payload),
            durable_sequence: 0,
            fence_valid: false,
            layout_dirty: true, // Recovery reconstructed the latest index.
            layout_updates: BTreeSet::new(),
            layout_log_records: 0,
            layout_log_files: 0,
            receipt_order: state
                .pages
                .values()
                .map(|p| (p.sequence, p.logical))
                .collect(),
            state,
            pending: BTreeMap::new(),
            capacity: queue_capacity,
            failed: false,
            flush_stats: FlushStats::default(),
            _owner: lock,
        })
    }

    /// Open a terminal epoch for status/idempotent seal after forward recovery.
    /// There is deliberately no writable OverlayBD handle in this object.
    pub fn open_terminal(directory: impl AsRef<Path>, capacity: usize) -> Result<Self> {
        let directory = fs::canonicalize(directory)?;
        let lock = Lock::try_exclusive(&directory.join("owner.lock"))?.context("upper busy")?;
        let state: State = read_json(&directory.join("state.json"))?;
        validate_identity(&directory, &state)?;
        ensure!(
            state.seal_eof.is_some() && directory.join("sealed.json").exists(),
            "seal recovery incomplete"
        );
        Ok(Self {
            directory,
            file: None,
            payload: None,
            durable_sequence: state.sequence,
            fence_valid: true,
            layout_dirty: false,
            layout_updates: BTreeSet::new(),
            layout_log_records: 0,
            layout_log_files: 0,
            receipt_order: state
                .pages
                .values()
                .map(|p| (p.sequence, p.logical))
                .collect(),
            state,
            pending: BTreeMap::new(),
            capacity,
            failed: false,
            flush_stats: FlushStats::default(),
            _owner: lock,
        })
    }
}

fn layout_deltas(directory: &Path) -> Result<Vec<(u64, PathBuf)>> {
    let mut deltas = Vec::new();
    for entry in fs::read_dir(directory)? {
        let path = entry?.path();
        if let Some(name) = path.file_name().and_then(|s| s.to_str()) {
            if let Some(number) = name.strip_prefix("layout-").and_then(|s| s.strip_suffix(".json")) {
                deltas.push((number.parse::<u64>().context("invalid layout delta name")?, path));
            }
        }
    }
    deltas.sort_unstable_by_key(|(sequence, _)| *sequence);
    Ok(deltas)
}

fn validate_identity(directory: &Path, state: &State) -> Result<()> {
    let meta = fs::metadata(directory.join("upper.data"))?;
    ensure!(
        matches!(state.version, 1 | 2)
            && meta.dev() == state.identity.device
            && meta.ino() == state.identity.inode,
        "upper identity changed"
    );
    Ok(())
}

async fn open_writer(directory: &Path) -> Result<(LSMTFile, Arc<LocalFile>)> {
    let payload = Arc::new(LocalFile::open_rw(directory.join("upper.data"), false)?);
    let file = open_file_rw(
        payload.clone(),
        Some(Arc::new(LocalFile::open_rw(
            directory.join("upper.index"),
            false,
        )?)),
    )
    .await?;
    Ok((file, payload))
}

async fn finish_seal(directory: &Path, state: &State) -> Result<SealedUpper> {
    validate_identity(directory, state)?;
    let path = directory.join("upper.data");
    let reader = LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(&path)?)).await?;
    ensure!(
        reader.size().await? == state.length,
        "sealed length mismatch"
    );
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    File::open(&path)?.sync_all()?;
    let result = SealedUpper {
        path,
        fence: Fence {
            identity: state.identity.clone(),
            sequence: state.sequence,
        },
        pages: state.pages.values().cloned().collect(),
        body_copy_bytes: 0,
        index_trailer_bytes: fs::metadata(directory.join("upper.data"))?.len()
            - state.seal_eof.context("missing seal intent")?,
    };
    write_json(&directory.join("sealed.json"), &result)?;
    Ok(result)
}

/// Replay an interrupted tail append using the recorded payload EOF. The old
/// epoch stays terminal even if its trailer was only partly written.
pub async fn recover_seal(directory: impl AsRef<Path>) -> Result<SealedUpper> {
    let directory = fs::canonicalize(directory)?;
    let _lock = Lock::try_exclusive(&directory.join("owner.lock"))?.context("upper busy")?;
    let state: State = read_json(&directory.join("state.json"))?;
    validate_identity(&directory, &state)?;
    let eof = state.seal_eof.context("no seal intent")?;
    let path = directory.join("upper.data");
    if LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(&path)?))
        .await
        .is_err()
    {
        ensure!(fs::metadata(&path)?.len() >= eof, "payload was truncated");
        OpenOptions::new().write(true).open(&path)?.set_len(eof)?;
        let (file, payload) = open_writer(&directory).await?;
        file.close_seal().await?;
        file.sync().await?;
        drop(file);
        drop(payload);
    }
    finish_seal(&directory, &state).await
}

#[cfg(test)]
mod receipt_cursor_tests {
    use super::*;

    #[test]
    fn coalesced_writes_preserve_cursor_and_existing_delivery_receipts() -> Result<()> {
        let directory = tempfile::tempdir()?;
        tokio::runtime::Runtime::new()?.block_on(async {
            let path = directory.path().join("upper");
            let mut upper = OverlayUpper::create(&path, "coalesced", 1, 4 * PAGE_SIZE, 1).await?;
            let identity = upper.identity().clone();
            upper.write_page(&identity, 0, &[1; PAGE_SIZE as usize]).await?;
            let cursor = upper.sequence();
            upper.write_pages_coalesced(0, &[2; 2 * PAGE_SIZE as usize]).await?;
            assert_eq!(upper.pending.len(), 1);
            assert_eq!(upper.drain(1), vec![upper.state.pages[&0].clone()]);
            let changes = upper.delta_since(cursor)?;
            assert_eq!(changes.len(), 2);
            assert!(changes.iter().all(|r| r.sequence > cursor));
            let fence = upper.flush().await?;
            let sealed = upper.seal(&fence, None).await?;
            assert_eq!(sealed.pages, upper.delta());
            Ok(())
        })
    }

    #[test]
    fn layout_journal_is_bounded_and_replays_allocation_generations() -> Result<()> {
        let directory = tempfile::tempdir()?;
        tokio::runtime::Runtime::new()?.block_on(async {
            let path = directory.path().join("upper");
            let mut upper = OverlayUpper::create(&path, "layout", 1, 1024 * PAGE_SIZE, 256).await?;
            let identity = upper.identity().clone();
            for first in (0..512).step_by(256) {
                upper.write_pages(&identity, first * PAGE_SIZE, &vec![1; 256 * PAGE_SIZE as usize]).await?;
                upper.drain(256);
            }
            upper.flush().await?;
            let snapshot = fs::read(path.join("state.json"))?;
            let mut old_delta = None;
            for value in 0..140 {
                upper.write_page(&identity, 0, &vec![(value % 2) as u8; PAGE_SIZE as usize]).await?;
                upper.flush().await?;
                let logs = layout_deltas(&path)?;
                assert!(logs.len() <= 64);
                if value == 0 {
                    assert_eq!(snapshot, fs::read(path.join("state.json"))?);
                    old_delta = Some((logs[0].1.clone(), fs::read(&logs[0].1)?));
                }
            }
            let expected = upper.state.pages[&0].clone();
            let durable = upper.sequence();
            drop(upper);
            // A crash after snapshot publication but before delta unlink may
            // leave this old file. It must never override the newer snapshot.
            let (old_path, old_bytes) = old_delta.unwrap();
            fs::write(old_path, old_bytes)?;
            let mut upper = OverlayUpper::reopen(&path, 256).await?;
            assert!(upper.sequence() > durable);
            assert_eq!(upper.state.pages[&0].allocation_generation, expected.allocation_generation);
            assert_eq!(upper.state.pages[&0].offset, expected.offset);
            assert_eq!(upper.read(0, PAGE_SIZE as usize).await?, vec![1; PAGE_SIZE as usize]);
            upper.flush().await?;
            assert!(layout_deltas(&path)?.is_empty());
            Ok(())
        })
    }

    #[test]
    fn stable_range_rewrites_follow_physical_slots_across_restart_and_seal() -> Result<()> {
        let directory = tempfile::tempdir()?;
        tokio::runtime::Runtime::new()?.block_on(async {
            let path = directory.path().join("upper");
            let mut upper = OverlayUpper::create(&path, "slots", 1, 4 * PAGE_SIZE, 16).await?;
            let identity = upper.identity().clone();
            // Physical allocation order deliberately differs from logical order.
            for page in [1, 3, 0, 2] {
                upper.write_page(&identity, page * PAGE_SIZE, &[1; PAGE_SIZE as usize]).await?;
            }
            upper.flush().await?;
            let original = upper.delta();
            let mut bytes = Vec::new();
            for value in 2..6 {
                bytes.extend_from_slice(&[value; PAGE_SIZE as usize]);
            }
            let receipts = upper.write_pages(&identity, 0, &bytes).await?;
            for (before, after) in original.iter().zip(&receipts) {
                assert_eq!(before.offset, after.offset);
                assert_eq!(before.allocation_generation, after.allocation_generation);
                assert!(after.sequence > before.sequence);
            }
            upper.flush().await?;
            drop(upper);
            let mut upper = OverlayUpper::reopen(&path, 16).await?;
            assert_eq!(upper.read(0, bytes.len()).await?, bytes);
            bytes[PAGE_SIZE as usize..2 * PAGE_SIZE as usize].fill(0);
            upper.write_pages(&identity, 0, &bytes).await?;
            assert!(upper.delta()[1].offset.is_none());
            bytes[PAGE_SIZE as usize..2 * PAGE_SIZE as usize].fill(9);
            upper.write_pages(&identity, 0, &bytes).await?;
            let fence = upper.flush().await?;
            let sealed = upper.seal(&fence, None).await?;
            let reader = LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(sealed.path)?)).await?;
            assert_eq!(reader.read_at(0, bytes.len()).await?.as_ref(), bytes);
            Ok(())
        })
    }

    #[test]
    fn stable_rewrite_fences_survive_restart_and_layout_changes() -> Result<()> {
        let directory = tempfile::tempdir()?;
        tokio::runtime::Runtime::new()?.block_on(async {
            let path = directory.path().join("upper");
            let mut upper = OverlayUpper::create(&path, "fence", 1, 4 * PAGE_SIZE, 16).await?;
            let identity = upper.identity().clone();
            upper.write_page(&identity, 0, &[1; PAGE_SIZE as usize]).await?;
            upper.flush().await?;
            let original = fs::read(path.join("state.json"))?;
            for value in 2..=8 {
                upper.write_page(&identity, 0, &[value; PAGE_SIZE as usize]).await?;
                upper.flush().await?;
                assert_eq!(fs::read(path.join("state.json"))?, original);
            }
            let durable = upper.sequence();
            drop(upper);
            let mut upper = OverlayUpper::reopen(&path, 16).await?;
            assert!(upper.sequence() > durable);
            assert_eq!(upper.read(0, PAGE_SIZE as usize).await?, vec![8; PAGE_SIZE as usize]);
            // New slots and ZERO transitions replace the full layout; their
            // newer state must take precedence over the previous small fence.
            upper.write_page(&identity, PAGE_SIZE, &[9; PAGE_SIZE as usize]).await?;
            upper.write_page(&identity, 0, &[0; PAGE_SIZE as usize]).await?;
            upper.flush().await?;
            let zero_sequence = upper.sequence();
            drop(upper);
            let mut upper = OverlayUpper::reopen(&path, 16).await?;
            assert!(upper.sequence() > zero_sequence);
            assert_eq!(upper.read(0, PAGE_SIZE as usize).await?, vec![0; PAGE_SIZE as usize]);
            assert_eq!(upper.read(PAGE_SIZE, PAGE_SIZE as usize).await?, vec![9; PAGE_SIZE as usize]);
            assert!(upper.delta().iter().any(|p| p.logical == 0 && p.offset.is_none()));
            upper.write_page(&identity, 0, &[10; PAGE_SIZE as usize]).await?;
            let fence = upper.flush().await?;
            assert!(upper.seal(&fence, Some(SealStop::Intent)).await.is_err());
            drop(upper);
            let sealed = recover_seal(&path).await?;
            assert_eq!(sealed.fence.sequence, fence.sequence);
            assert_eq!(sealed.pages.len(), 2);
            Ok(())
        })
    }

    #[test]
    fn coalesced_receipt_index_survives_rewrites_zero_and_reopen() -> Result<()> {
        eprintln!("P08_LAYOUT {{\"upper_identity_bytes\":{},\"receipt_bytes\":{},\"cursor_index_payload_bytes\":{}}}",
            std::mem::size_of::<UpperIdentity>(), std::mem::size_of::<Receipt>(),
            std::mem::size_of::<(u64, u64)>());
        let directory = tempfile::tempdir()?;
        tokio::runtime::Runtime::new()?.block_on(async {
            let path = directory.path().join("upper");
            let mut upper = OverlayUpper::create(&path, "cursor", 1, 2048 * PAGE_SIZE, 256).await?;
            let identity = upper.identity().clone();
            for first in (0..2048).step_by(256) {
                upper
                    .write_pages(
                        &identity,
                        first * PAGE_SIZE,
                        &vec![3; 256 * PAGE_SIZE as usize],
                    )
                    .await?;
                upper.drain(256);
            }
            let initial = upper.sequence();
            let offset = upper.state.pages[&(1000 * PAGE_SIZE)].offset;
            assert_eq!(upper.delta_since(0)?.len(), 2048);
            assert!(upper.delta_since(initial)?.is_empty());
            for _ in 0..1024 {
                upper
                    .write_page(&identity, 1000 * PAGE_SIZE, &[9; PAGE_SIZE as usize])
                    .await?;
                upper.drain(256);
            }
            upper
                .write_page(&identity, 1500 * PAGE_SIZE, &[0; PAGE_SIZE as usize])
                .await?;
            let changes = upper.delta_since(initial)?;
            assert_eq!(changes.len(), 2);
            assert_eq!(changes[0].logical, 1000 * PAGE_SIZE);
            assert_eq!(changes[0].offset, offset);
            assert_eq!(changes[1].offset, None);
            assert_eq!(upper.receipt_order.len(), upper.receipt_count());
            assert_eq!(upper.receipt_order.len(), 2048);
            assert!(upper.delta_since(upper.sequence() + 1).is_err());
            let before = upper.sequence();
            upper.flush().await?;
            drop(upper);
            let mut upper = OverlayUpper::reopen(&path, 256).await?;
            // Reopen assigns the same recovery watermark to many pages. The
            // (sequence, logical) key must retain all of them, not one per seq.
            assert_eq!(upper.delta_since(before)?.len(), 2048);
            assert_eq!(upper.receipt_order.len(), 2048);
            assert_eq!(upper.read(1000 * PAGE_SIZE, 4096).await?, vec![9; 4096]);
            let fence = upper.flush().await?;
            upper.seal(&fence, None).await?;
            drop(upper);
            let upper = OverlayUpper::open_terminal(&path, 256)?;
            assert_eq!(upper.delta_since(0)?.len(), 2048);
            assert!(upper.delta_since(upper.sequence())?.is_empty());
            Ok(())
        })
    }
}
