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
    os::{
        fd::AsRawFd,
        unix::fs::{MetadataExt, PermissionsExt},
    },
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicI32, AtomicU64, Ordering},
        mpsc, Arc,
    },
    time::Instant,
};

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UpperIdentity {
    pub owner: Arc<str>,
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
    /// Changes only when membership or the physical slot changes.
    #[serde(default)]
    pub layout_revision: u64,
    /// None is an explicit ZERO override, never a hole falling through lower.
    pub offset: Option<u64>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Fence {
    pub identity: UpperIdentity,
    pub sequence: u64,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(try_from = "StoredState")]
struct State {
    version: u32,
    identity: UpperIdentity,
    length: u64,
    sequence: u64,
    #[serde(default)]
    layout_revision: u64,
    pages: BTreeMap<u64, Receipt>,
    /// Set durably before seal starts. An interrupted seal can only go forward.
    seal_eof: Option<u64>,
}

#[derive(Deserialize)]
#[serde(try_from = "StoredDelta")]
struct LayoutDelta {
    identity: UpperIdentity,
    sequence: u64,
    #[serde(default)]
    layout_revision: u64,
    pages: Vec<Receipt>,
}

// Version 4 stores owner/epoch/object identity once. Runtime receipts retain
// the public shape; source strings are shared within an epoch, and streaming
// serialization never clones a full table merely to change its wire format.
#[derive(Deserialize)]
#[serde(untagged)]
enum StoredPage {
    Compact((Option<u64>, u64, u64, u64)),
    Legacy(Receipt),
}
#[derive(Deserialize)]
struct StoredState {
    version: u32,
    identity: UpperIdentity,
    length: u64,
    sequence: u64,
    #[serde(default)]
    layout_revision: u64,
    pages: BTreeMap<u64, StoredPage>,
    seal_eof: Option<u64>,
}
fn restore_receipt(page: StoredPage, logical: u64, identity: &UpperIdentity, version: u32) -> std::result::Result<Receipt, String> {
    match page {
        StoredPage::Compact((offset, allocation_generation, sequence, layout_revision)) => {
            if version != 4 { return Err("compact page requires state version 4".into()); }
            Ok(Receipt { identity:identity.clone(), logical, offset, allocation_generation, sequence, layout_revision })
        }
        StoredPage::Legacy(mut receipt) => {
            if receipt.logical != logical || &receipt.identity != identity {
                return Err("stored receipt identity/logical changed".into());
            }
            receipt.identity = identity.clone();
            Ok(receipt)
        }
    }
}
impl TryFrom<StoredState> for State {
    type Error = String;
    fn try_from(s: StoredState) -> std::result::Result<Self, String> {
        if !(1..=4).contains(&s.version) { return Err("unsupported upper state version".into()); }
        let mut pages = BTreeMap::new();
        for (logical, page) in s.pages {
            pages.insert(logical, restore_receipt(page, logical, &s.identity, s.version)?);
        }
        Ok(Self { version:s.version, identity:s.identity, length:s.length, sequence:s.sequence,
            layout_revision:s.layout_revision, pages, seal_eof:s.seal_eof })
    }
}
struct StatePages<'a>(&'a BTreeMap<u64, Receipt>);
impl Serialize for StatePages<'_> {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        use serde::ser::SerializeMap;
        let mut map = serializer.serialize_map(Some(self.0.len()))?;
        for (logical, p) in self.0 {
            map.serialize_entry(logical, &(p.offset, p.allocation_generation, p.sequence, p.layout_revision))?;
        }
        map.end()
    }
}
impl Serialize for State {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        use serde::ser::SerializeStruct;
        let mut s = serializer.serialize_struct("State", 7)?;
        s.serialize_field("version", &4u32)?;
        s.serialize_field("identity", &self.identity)?;
        s.serialize_field("length", &self.length)?;
        s.serialize_field("sequence", &self.sequence)?;
        s.serialize_field("layout_revision", &self.layout_revision)?;
        s.serialize_field("pages", &StatePages(&self.pages))?;
        s.serialize_field("seal_eof", &self.seal_eof)?;
        s.end()
    }
}
#[derive(Deserialize)]
#[serde(untagged)]
enum StoredDeltaPage {
    Compact((u64, Option<u64>, u64, u64, u64)),
    Legacy(Receipt),
}
#[derive(Deserialize)]
struct StoredDelta {
    #[serde(default)]
    version: u32,
    identity: UpperIdentity,
    sequence: u64,
    #[serde(default)]
    layout_revision: u64,
    pages: Vec<StoredDeltaPage>,
}
impl TryFrom<StoredDelta> for LayoutDelta {
    type Error = String;
    fn try_from(s: StoredDelta) -> std::result::Result<Self, String> {
        if !matches!(s.version, 0 | 4) { return Err("unsupported layout delta version".into()); }
        let mut pages = Vec::with_capacity(s.pages.len());
        for page in s.pages {
            let (logical, page) = match page {
                StoredDeltaPage::Compact((l,o,a,q,r)) => (l, StoredPage::Compact((o,a,q,r))),
                StoredDeltaPage::Legacy(p) => (p.logical, StoredPage::Legacy(p)),
            };
            pages.push(restore_receipt(page, logical, &s.identity, s.version)?);
        }
        Ok(Self { identity:s.identity, sequence:s.sequence, layout_revision:s.layout_revision, pages })
    }
}
struct DeltaPages<'a>(&'a [Receipt]);
impl Serialize for DeltaPages<'_> {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq;
        let mut seq = serializer.serialize_seq(Some(self.0.len()))?;
        for p in self.0 {
            seq.serialize_element(&(p.logical, p.offset, p.allocation_generation, p.sequence, p.layout_revision))?;
        }
        seq.end()
    }
}
impl Serialize for LayoutDelta {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        use serde::ser::SerializeStruct;
        let mut s = serializer.serialize_struct("LayoutDelta", 5)?;
        s.serialize_field("version", &4u32)?;
        s.serialize_field("identity", &self.identity)?;
        s.serialize_field("sequence", &self.sequence)?;
        s.serialize_field("layout_revision", &self.layout_revision)?;
        s.serialize_field("pages", &DeltaPages(&self.pages))?;
        s.end()
    }
}
#[derive(Serialize, Deserialize)]
struct SealIntent {
    identity: UpperIdentity,
    sequence: u64,
    layout_revision: u64,
    eof: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct SealedUpper {
    pub path: PathBuf,
    pub fence: Fence,
    #[serde(default)]
    pub layout_revision: u64,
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
    pub data_only_calls: u64,
    pub data_index_calls: u64,
}

pub const CHUNK_PAGES: u64 = 64;
pub const CHUNK_SIZE: u64 = CHUNK_PAGES * PAGE_SIZE;

#[derive(Clone, Debug, Serialize)]
pub struct LayoutRun {
    pub first: u32,
    pub pages: u32,
    pub offset: Option<u64>,
}

#[derive(Clone, Debug, Serialize)]
pub struct LayoutChunk {
    pub logical: u64,
    pub revision: u64,
    pub members: u64,
    pub runs: Vec<LayoutRun>,
}

#[derive(Clone, Copy, Default)]
struct ChunkState {
    revision: u64,
    members: u64,
}

/// C entries regardless of how often an existing member is overwritten.
#[derive(Default)]
struct LayoutDirectory {
    chunks: BTreeMap<u64, ChunkState>,
    order: BTreeSet<(u64, u64)>,
}

impl LayoutDirectory {
    fn register(&mut self, receipt: &Receipt) {
        let logical = receipt.logical / CHUNK_SIZE * CHUNK_SIZE;
        let chunk = self.chunks.entry(logical).or_default();
        self.order.remove(&(chunk.revision, logical));
        chunk.members |= 1 << ((receipt.logical - logical) / PAGE_SIZE);
        chunk.revision = chunk.revision.max(receipt.layout_revision);
        self.order.insert((chunk.revision, logical));
    }

    fn from_pages(pages: &BTreeMap<u64, Receipt>) -> Self {
        let mut directory = Self::default();
        for receipt in pages.values() {
            directory.register(receipt);
        }
        directory
    }
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct WriteStats {
    pub first_write_pages: u64,
    pub stable_rewrite_pages: u64,
    pub mapping_changes: u64,
    pub data_bytes: u64,
    pub writeback_hints: u64,
    pub writeback_hint_ns: u64,
}

#[derive(Default)]
struct WritebackPending {
    range: Option<(u64, u64)>,
    queued: bool,
}
struct WritebackJob {
    file: File,
    pending: std::sync::Mutex<WritebackPending>,
    done: std::sync::Condvar,
    calls: Arc<AtomicU64>,
    elapsed: Arc<AtomicU64>,
    error: Arc<AtomicI32>,
}
struct WritebackExecutor {
    sender: mpsc::SyncSender<Option<Arc<WritebackJob>>>,
    worker: Option<std::thread::JoinHandle<()>>,
}
impl WritebackExecutor {
    fn start() -> Result<Arc<Self>> {
        let (sender, receiver) = mpsc::sync_channel::<Option<Arc<WritebackJob>>>(64);
        let again = sender.clone();
        let worker = std::thread::Builder::new()
            .name("idax-writeback".into())
            .spawn(move || {
                while let Ok(Some(job)) = receiver.recv() {
                    let range = {
                        let mut state = job.pending.lock().unwrap();
                        state.range.take().map(|(start, end)| {
                            let stop = end.min(start + (16 << 20));
                            if stop < end {
                                state.range = Some((stop, end));
                            }
                            (start, stop)
                        })
                    };
                    if let Some((start, end)) = range {
                        let now = Instant::now();
                        let rc = unsafe {
                            libc::sync_file_range(
                                job.file.as_raw_fd(),
                                start as i64,
                                (end - start) as i64,
                                libc::SYNC_FILE_RANGE_WRITE,
                            )
                        };
                        job.calls.fetch_add(1, Ordering::Relaxed);
                        job.elapsed
                            .fetch_add(now.elapsed().as_nanos() as u64, Ordering::Relaxed);
                        if rc != 0 {
                            job.error.store(
                                std::io::Error::last_os_error()
                                    .raw_os_error()
                                    .unwrap_or(libc::EIO),
                                Ordering::Release,
                            );
                        }
                    }
                    let mut state = job.pending.lock().unwrap();
                    if job.error.load(Ordering::Acquire) == 0
                        && state.range.is_some()
                        && again.try_send(Some(job.clone())).is_ok()
                    {
                        continue;
                    }
                    state.queued = false;
                    job.done.notify_all();
                }
            })?;
        Ok(Arc::new(Self {
            sender,
            worker: Some(worker),
        }))
    }
    fn shared() -> Result<Arc<Self>> {
        static SHARED: std::sync::OnceLock<std::sync::Mutex<std::sync::Weak<WritebackExecutor>>> =
            std::sync::OnceLock::new();
        let mut saved = SHARED.get_or_init(Default::default).lock().unwrap();
        if let Some(executor) = saved.upgrade() {
            return Ok(executor);
        }
        let executor = Self::start()?;
        *saved = Arc::downgrade(&executor);
        Ok(executor)
    }
}
impl Drop for WritebackExecutor {
    fn drop(&mut self) {
        let _ = self.sender.send(None);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}

/// Epochs retain separate files, ranges and errors on a bounded shared queue.
struct DataWriteback {
    executor: Option<Arc<WritebackExecutor>>,
    job: Arc<WritebackJob>,
    calls: Arc<AtomicU64>,
    elapsed: Arc<AtomicU64>,
    error: Arc<AtomicI32>,
}
impl DataWriteback {
    fn start(path: &Path) -> Result<Self> {
        Self::with_mode(
            path,
            &std::env::var("IDAX_HOST_WRITEBACK").unwrap_or_else(|_| "shared".into()),
        )
    }
    fn with_mode(path: &Path, mode: &str) -> Result<Self> {
        let executor = match mode {
            "shared" => Some(WritebackExecutor::shared()?),
            "per-upper" => Some(WritebackExecutor::start()?),
            "off" => None,
            _ => anyhow::bail!("unknown host writeback mode: {mode}"),
        };
        let calls = Arc::new(AtomicU64::new(0));
        let elapsed = Arc::new(AtomicU64::new(0));
        let error = Arc::new(AtomicI32::new(0));
        let job = Arc::new(WritebackJob {
            file: File::open(path)?,
            pending: Default::default(),
            done: Default::default(),
            calls: calls.clone(),
            elapsed: elapsed.clone(),
            error: error.clone(),
        });
        Ok(Self {
            executor,
            job,
            calls,
            elapsed,
            error,
        })
    }
    fn check(&self) -> Result<()> {
        let error = self.error.load(Ordering::Acquire);
        ensure!(
            error == 0,
            "data writeback: {}",
            std::io::Error::from_raw_os_error(error)
        );
        Ok(())
    }
    fn nudge(&self, start: u64, end: u64) -> Result<()> {
        self.check()?;
        let Some(executor) = &self.executor else {
            return Ok(());
        };
        let mut state = self.job.pending.lock().unwrap();
        state.range = Some(match state.range {
            Some((first, last)) => (first.min(start), last.max(end)),
            None => (start, end),
        });
        if !state.queued {
            match executor.sender.try_send(Some(self.job.clone())) {
                Ok(()) => state.queued = true,
                // The next nudge can submit this coalesced range. fsync covers
                // all data even when the optional early-write queue is full.
                Err(mpsc::TrySendError::Full(_)) => (),
                Err(mpsc::TrySendError::Disconnected(_)) => {
                    anyhow::bail!("data writeback worker stopped")
                }
            }
        }
        Ok(())
    }
    fn drain(&self) -> Result<()> {
        let mut state = self.job.pending.lock().unwrap();
        while state.queued {
            state = self.job.done.wait(state).unwrap();
        }
        self.check()
    }
}
impl Drop for DataWriteback {
    fn drop(&mut self) {
        let _ = self.drain();
    }
}

pub struct OverlayUpper {
    directory: PathBuf,
    file: Option<LSMTFile>,
    /// The same payload handle owned by LSMT. Existing nonzero slots can be
    /// overwritten without rebuilding an unchanged logical mapping.
    payload: Option<Arc<LocalFile>>,
    data_writeback: Option<DataWriteback>,
    writeback_start: u64,
    writeback_end: u64,
    state: State,
    /// Coalesced bounded delivery queue; the epoch delta survives draining it.
    pending: BTreeMap<u64, Receipt>,
    layout: LayoutDirectory,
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
    write_stats: WriteStats,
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
            version: 4,
            identity: UpperIdentity {
                owner: owner.into(),
                epoch,
                device: meta.dev(),
                inode: meta.ino(),
            },
            length,
            sequence: 0,
            layout_revision: 0,
            pages: BTreeMap::new(),
            seal_eof: None,
        };
        let mut upper = Self {
            directory: directory.clone(),
            file: Some(file),
            data_writeback: Some(DataWriteback::start(&directory.join("upper.data"))?),
            writeback_start: u64::MAX,
            writeback_end: 0,
            payload: Some(data),
            state,
            pending: BTreeMap::new(),
            layout: LayoutDirectory::default(),
            capacity: queue_capacity,
            durable_sequence: 0,
            fence_valid: false,
            layout_dirty: true,
            layout_updates: BTreeSet::new(),
            layout_log_records: 0,
            layout_log_files: 0,
            failed: false,
            flush_stats: FlushStats::default(),
            write_stats: WriteStats::default(),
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
    /// Physical payload ranges, excluding the container header and index.
    /// Identity/offset lineage, never byte contents, defines these copies.
    pub fn data_ranges(&self) -> Vec<(u64, u64)> {
        let mut offsets: Vec<_> = self.state.pages.values().filter_map(|p| p.offset).collect();
        offsets.sort_unstable();
        offsets.dedup();
        let mut ranges: Vec<(u64, u64)> = Vec::new();
        for offset in offsets {
            if let Some(last) = ranges.last_mut().filter(|last| last.0 + last.1 == offset) {
                last.1 += 4096;
            } else {
                ranges.push((offset, 4096));
            }
        }
        ranges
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
    pub fn write_stats(&self) -> WriteStats {
        let mut stats = self.write_stats.clone();
        if let Some(worker) = &self.data_writeback {
            stats.writeback_hints = worker.calls.load(Ordering::Relaxed);
            stats.writeback_hint_ns = worker.elapsed.load(Ordering::Relaxed);
        }
        stats
    }
    pub fn layout_revision(&self) -> u64 {
        self.state.layout_revision
    }
    pub fn durable_sequence(&self) -> u64 {
        self.durable_sequence
    }
    pub fn chunk_count(&self) -> usize {
        self.layout.chunks.len()
    }
    /// Layout consumers use this cursor; stable overwrites enqueue no work.
    pub fn layout_since(&self, revision: u64) -> Result<Vec<LayoutChunk>> {
        ensure!(
            revision <= self.layout_revision(),
            "layout cursor exceeds current revision"
        );
        let mut result = Vec::new();
        for &(_, logical) in self.layout.order.range((
            std::ops::Bound::Excluded((revision, u64::MAX)),
            std::ops::Bound::Unbounded,
        )) {
            let chunk = self.layout.chunks[&logical];
            let mut runs: Vec<LayoutRun> = Vec::new();
            for (&page, receipt) in self.state.pages.range(logical..logical + CHUNK_SIZE) {
                let first = ((page - logical) / PAGE_SIZE) as u32;
                if let Some(last) = runs.last_mut() {
                    if last.first + last.pages == first
                        && last.offset.map(|o| o + u64::from(last.pages) * PAGE_SIZE)
                            == receipt.offset
                    {
                        last.pages += 1;
                        continue;
                    }
                }
                runs.push(LayoutRun {
                    first,
                    pages: 1,
                    offset: receipt.offset,
                });
            }
            result.push(LayoutChunk {
                logical,
                revision: chunk.revision,
                members: chunk.members,
                runs,
            });
        }
        Ok(result)
    }
    /// Compatibility query for data-completion consumers. Sorting is paid by
    /// the caller; the write path maintains only the chunk layout directory.
    pub fn delta_since(&self, sequence: u64) -> Result<Vec<Receipt>> {
        ensure!(
            sequence <= self.sequence(),
            "receipt cursor exceeds current sequence"
        );
        let mut pages: Vec<_> = self
            .state
            .pages
            .values()
            .filter(|p| p.sequence > sequence)
            .cloned()
            .collect();
        pages.sort_unstable_by_key(|p| (p.sequence, p.logical));
        Ok(pages)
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

    /// Submit a contiguous device range, reusing physical slots for all bytes.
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
    /// consumes the epoch's layout directory through `layout_since`, so
    /// there is no second per-request receipt queue to populate and drain.
    pub async fn write_pages_coalesced(&mut self, logical: u64, bytes: &[u8]) -> Result<()> {
        self.write_pages_inner(logical, bytes, false).await?;
        Ok(())
    }

    /// Device discard has deterministic zero-read semantics. Retain ownership
    /// of existing slots until the epoch is sealed; new ranges register once.
    pub async fn discard_pages(&mut self, logical: u64, length: u64) -> Result<()> {
        ensure!(
            logical % PAGE_SIZE == 0
                && length > 0
                && length % PAGE_SIZE == 0
                && logical < self.length()
                && length <= self.length() - logical,
            "discard must contain complete aligned device pages"
        );
        self.writable()?;
        self.sequence()
            .checked_add(length / PAGE_SIZE)
            .context("sequence exhausted")?;
        let zeros = vec![0; length.min(CHUNK_SIZE) as usize];
        let mut done = 0;
        while done < length {
            let count = (length - done).min(CHUNK_SIZE) as usize;
            self.write_pages_coalesced(logical + done, &zeros[..count])
                .await?;
            done += count as u64;
        }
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
        self.state
            .layout_revision
            .checked_add(pages as u64)
            .context("layout revision exhausted")?;
        let stable_offsets: Option<Vec<Option<u64>>> = (0..pages)
            .map(|n| {
                Some(Some(
                    self.state
                        .pages
                        .get(&(logical + n as u64 * PAGE_SIZE))?
                        .offset?,
                ))
            })
            .collect();
        let result: Result<Vec<Option<u64>>> = async {
            let file = self.writable()?;
            if let Some(offsets) = stable_offsets {
                let payload = self.payload.as_ref().context("payload closed")?;
                let mut first = 0;
                while first < pages {
                    let mut end = first + 1;
                    while end < pages && offsets[end] == Some(offsets[end - 1].unwrap() + PAGE_SIZE)
                    {
                        end += 1;
                    }
                    let data = &bytes[first * PAGE_SIZE as usize..end * PAGE_SIZE as usize];
                    ensure!(
                        payload.write_at_sync_pwrite(offsets[first].unwrap(), data)? == data.len(),
                        "short stable-slot write"
                    );
                    first = end;
                }
                return Ok(offsets);
            }
            // Content never selects DATA versus ZERO. Hybrid LSMT allocates
            // missing slots and preserves existing slots, including all-zero data.
            ensure!(
                file.write_at(logical, bytes).await? == bytes.len(),
                "short OverlayBD range write"
            );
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
            if let Some(offset) = offset {
                self.writeback_start = self.writeback_start.min(offset);
                self.writeback_end = self.writeback_end.max(offset + PAGE_SIZE);
            }
            let logical = logical + n as u64 * PAGE_SIZE;
            self.state.sequence += 1;
            let receipt = match self.state.pages.entry(logical) {
                Entry::Occupied(entry) => {
                    let receipt = entry.into_mut();
                    if receipt.offset != offset {
                        receipt.allocation_generation =
                            match receipt.allocation_generation.checked_add(1) {
                                Some(generation) => generation,
                                None => {
                                    self.failed = true;
                                    anyhow::bail!("allocation generation exhausted");
                                }
                            };
                        receipt.offset = offset;
                        self.state.layout_revision += 1;
                        receipt.layout_revision = self.state.layout_revision;
                        self.write_stats.mapping_changes += 1;
                        self.layout_updates.insert(logical);
                        self.layout.register(receipt);
                    } else {
                        self.write_stats.stable_rewrite_pages += 1;
                    }
                    receipt.sequence = self.state.sequence;
                    receipt
                }
                Entry::Vacant(entry) => {
                    self.layout_updates.insert(logical);
                    self.state.layout_revision += 1;
                    self.write_stats.first_write_pages += 1;
                    self.write_stats.mapping_changes += 1;
                    let receipt = entry.insert(Receipt {
                        identity: self.state.identity.clone(),
                        logical,
                        allocation_generation: 1,
                        sequence: self.state.sequence,
                        layout_revision: self.state.layout_revision,
                        offset,
                    });
                    self.layout.register(receipt);
                    receipt
                }
            };
            if enqueue {
                self.pending.insert(logical, receipt.clone());
                receipts.push(receipt.clone());
            } else if let Some(queued) = self.pending.get_mut(&logical) {
                // Mixing delivery modes must not leave an older queued receipt
                // behind a newer coalesced write to the same logical page.
                *queued = receipt.clone();
            }
        }
        let before = self.write_stats.data_bytes >> 20;
        self.write_stats.data_bytes += bytes.len() as u64;
        if self.write_stats.data_bytes >> 20 != before && self.writeback_end > self.writeback_start
        {
            if let Err(error) = self
                .data_writeback
                .as_ref()
                .context("writeback worker missing")?
                .nudge(self.writeback_start, self.writeback_end)
            {
                self.failed = true;
                return Err(error);
            }
            self.writeback_start = u64::MAX;
            self.writeback_end = 0;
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
        if let Some(worker) = &self.data_writeback {
            if let Err(error) = worker.drain() {
                self.failed = true;
                return Err(error);
            }
        }
        self.flush_stats.calls += 1;
        if self.fence_valid && self.durable_sequence == self.sequence() {
            self.flush_stats.clean += 1;
            return Ok(Fence {
                identity: self.identity().clone(),
                sequence: self.sequence(),
            });
        }
        let start = Instant::now();
        let result = if !self.layout_dirty && self.layout_updates.is_empty() {
            // Stable slots leave the LSMT recovery index unchanged. Its last
            // durable layout already names every overwritten byte; fdatasync
            // covers data and metadata needed to retrieve those bytes.
            self.flush_stats.data_only_calls += 1;
            let path = self.path();
            async {
                tokio::task::spawn_blocking(move || File::open(path)?.sync_data()).await??;
                Ok::<_, anyhow::Error>(())
            }
            .await
        } else {
            self.flush_stats.data_index_calls += 1;
            self.writable()?.sync().await
        };
        self.flush_stats.storage_sync_ns += start.elapsed().as_nanos() as u64;
        if let Err(error) = result {
            self.failed = true;
            return Err(error);
        }
        let start = Instant::now();
        if self.layout_dirty {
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
                layout_revision: self.layout_revision(),
                pages: self
                    .layout_updates
                    .iter()
                    .map(|key| self.state.pages[key].clone())
                    .collect(),
            };
            write_json(
                &self
                    .directory
                    .join(format!("layout-{:020}.json", self.sequence())),
                &delta,
            )?;
            self.layout_log_records += self.layout_updates.len();
            self.layout_log_files += 1;
            self.layout_updates.clear();
        } else {
            // Data and index are already durable. Atomic replacement of this
            // small fence preserves the restart watermark without serializing
            // every unchanged page. A newer full state supersedes an old fence.
            write_json(
                &self.directory.join("fence.json"),
                &Fence {
                    identity: self.identity().clone(),
                    sequence: self.sequence(),
                },
            )?;
        }
        self.durable_sequence = self.sequence();
        self.fence_valid = true;
        self.flush_stats.metadata_sync_ns += start.elapsed().as_nanos() as u64;
        Ok(Fence {
            identity: self.identity().clone(),
            sequence: self.durable_sequence,
        })
    }

    /// Called by runtime layout preparation after a durable FLUSH. The cut
    /// appends its remaining layout delta and never triggers a full snapshot.
    pub fn compact_directory(&mut self) -> Result<bool> {
        if !self.fence_valid
            || self.durable_sequence != self.sequence()
            || !self.layout_updates.is_empty()
            || (self.layout_log_files < 64
                && self.layout_log_records < self.state.pages.len().max(256))
        {
            return Ok(false);
        }
        write_json(&self.directory.join("state.json"), &self.state)?;
        for (_, path) in layout_deltas(&self.directory)? {
            fs::remove_file(path)?;
        }
        self.layout_log_records = 0;
        self.layout_log_files = 0;
        Ok(true)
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

    /// The directory was persisted by FLUSH; final publication records only
    /// its layout revision and data fence. Recovery expands the directory.
    pub async fn seal_compact(&mut self, fence: &Fence) -> Result<SealedUpper> {
        self.writable()?;
        ensure!(
            fence.identity == *self.identity()
                && fence.sequence == self.sequence()
                && self.fence_valid
                && fence.sequence == self.durable_sequence,
            "seal requires final fence"
        );
        let eof = fs::metadata(self.path())?.len();
        self.state.seal_eof = Some(eof);
        write_json(
            &self.directory.join("seal-intent.json"),
            &SealIntent {
                identity: self.identity().clone(),
                sequence: fence.sequence,
                layout_revision: self.layout_revision(),
                eof,
            },
        )?;
        let file = self.file.take().context("writer closed")?;
        file.close_seal().await?;
        file.sync().await?;
        drop(file);
        self.payload.take();
        let path = self.path();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
        File::open(&path)?.sync_all()?;
        let result = SealedUpper {
            path,
            fence: fence.clone(),
            layout_revision: self.layout_revision(),
            pages: Vec::new(),
            body_copy_bytes: 0,
            index_trailer_bytes: fs::metadata(self.path())?.len() - eof,
        };
        write_json(&self.directory.join("sealed.json"), &result)?;
        Ok(result)
    }

    /// Active recovery is explicitly separate from normal checkpoint work.
    pub async fn reopen(directory: impl AsRef<Path>, queue_capacity: usize) -> Result<Self> {
        ensure!(queue_capacity > 0, "invalid queue capacity");
        let directory = fs::canonicalize(directory)?;
        let lock = Lock::try_exclusive(&directory.join("owner.lock"))?.context("upper busy")?;
        ensure!(
            !directory.join("seal-intent.json").exists(),
            "seal intent exists; forward recovery required"
        );
        let mut state: State = read_json(&directory.join("state.json"))?;
        validate_identity(&directory, &state)?;
        for (sequence, path) in layout_deltas(&directory)? {
            if sequence <= state.sequence {
                continue;
            }
            let delta: LayoutDelta = read_json(&path)?;
            ensure!(
                delta.identity == state.identity && delta.sequence == sequence,
                "layout delta identity/sequence changed"
            );
            for receipt in delta.pages {
                ensure!(
                    receipt.identity == state.identity
                        && receipt.sequence <= sequence
                        && receipt.logical < state.length
                        && receipt.logical % PAGE_SIZE == 0
                        && receipt.offset.is_none_or(|o| o % PAGE_SIZE == 0),
                    "invalid layout delta"
                );
                state.pages.insert(receipt.logical, receipt);
            }
            state.sequence = sequence;
            state.layout_revision = state.layout_revision.max(delta.layout_revision);
        }
        let fence_path = directory.join("fence.json");
        if fence_path.exists() {
            let fence: Fence = read_json(&fence_path)?;
            ensure!(
                fence.identity == state.identity,
                "durable fence identity changed"
            );
            state.sequence = state.sequence.max(fence.sequence);
        }
        ensure!(
            state.seal_eof.is_none(),
            "seal intent exists; forward recovery required"
        );
        upgrade_layout(&mut state)?;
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
                    let generation = match state.pages.get(&logical) {
                        Some(p) => p
                            .allocation_generation
                            .checked_add(1)
                            .context("allocation generation exhausted")?,
                        None => 1,
                    };
                    state.layout_revision = state
                        .layout_revision
                        .checked_add(1)
                        .context("layout revision exhausted")?;
                    state.pages.insert(
                        logical,
                        Receipt {
                            identity: state.identity.clone(),
                            logical,
                            allocation_generation: generation,
                            sequence: state.sequence,
                            layout_revision: state.layout_revision,
                            offset,
                        },
                    );
                }
            }
        }
        Ok(Self {
            directory: directory.clone(),
            file: Some(file),
            data_writeback: Some(DataWriteback::start(&directory.join("upper.data"))?),
            writeback_start: u64::MAX,
            writeback_end: 0,
            payload: Some(payload),
            durable_sequence: 0,
            fence_valid: false,
            layout_dirty: true, // Recovery reconstructed the latest index.
            layout_updates: BTreeSet::new(),
            layout_log_records: 0,
            layout_log_files: 0,
            layout: LayoutDirectory::from_pages(&state.pages),
            state,
            pending: BTreeMap::new(),
            capacity: queue_capacity,
            failed: false,
            flush_stats: FlushStats::default(),
            write_stats: WriteStats::default(),
            _owner: lock,
        })
    }

    /// Open a terminal epoch for status/idempotent seal after forward recovery.
    /// There is deliberately no writable OverlayBD handle in this object.
    pub fn open_terminal(directory: impl AsRef<Path>, capacity: usize) -> Result<Self> {
        let directory = fs::canonicalize(directory)?;
        let lock = Lock::try_exclusive(&directory.join("owner.lock"))?.context("upper busy")?;
        let mut state: State = read_sealed_state(&directory)?;
        validate_identity(&directory, &state)?;
        upgrade_layout(&mut state)?;
        ensure!(
            state.seal_eof.is_some() && directory.join("sealed.json").exists(),
            "seal recovery incomplete"
        );
        Ok(Self {
            directory: directory.clone(),
            file: None,
            payload: None,
            data_writeback: None,
            writeback_start: u64::MAX,
            writeback_end: 0,
            durable_sequence: state.sequence,
            fence_valid: true,
            layout_dirty: false,
            layout_updates: BTreeSet::new(),
            layout_log_records: 0,
            layout_log_files: 0,
            layout: LayoutDirectory::from_pages(&state.pages),
            state,
            pending: BTreeMap::new(),
            capacity,
            failed: false,
            flush_stats: FlushStats::default(),
            write_stats: WriteStats::default(),
            _owner: lock,
        })
    }
}

fn read_sealed_state(directory: &Path) -> Result<State> {
    let mut state: State = read_json(&directory.join("state.json"))?;
    if !directory.join("seal-intent.json").exists() {
        return Ok(state);
    }
    let intent: SealIntent = read_json(&directory.join("seal-intent.json"))?;
    ensure!(
        intent.identity == state.identity,
        "seal intent identity changed"
    );
    for (sequence, path) in layout_deltas(directory)? {
        if sequence <= state.sequence {
            continue;
        }
        let delta: LayoutDelta = read_json(&path)?;
        ensure!(
            delta.identity == state.identity
                && delta.sequence == sequence
                && sequence <= intent.sequence,
            "sealed directory sequence mismatch"
        );
        for page in delta.pages {
            ensure!(page.identity == state.identity && page.sequence <= sequence
                && page.logical < state.length && page.logical % PAGE_SIZE == 0
                && page.offset.is_none_or(|o| o % PAGE_SIZE == 0),
                "invalid sealed layout delta");
            state.pages.insert(page.logical, page);
        }
        state.sequence = sequence;
        state.layout_revision = delta.layout_revision;
    }
    ensure!(
        state.layout_revision == intent.layout_revision,
        "sealed directory is incomplete"
    );
    state.sequence = intent.sequence;
    state.seal_eof = Some(intent.eof);
    Ok(state)
}

fn upgrade_layout(state: &mut State) -> Result<()> {
    // Version 1/2 receipts lack a layout revision. Assign it once during
    // migration; later process restarts preserve layout progress.
    for receipt in state.pages.values_mut() {
        if receipt.layout_revision == 0 {
            state.layout_revision = state
                .layout_revision
                .checked_add(1)
                .context("layout revision exhausted")?;
            receipt.layout_revision = state.layout_revision;
        }
    }
    state.version = 4;
    Ok(())
}

fn layout_deltas(directory: &Path) -> Result<Vec<(u64, PathBuf)>> {
    let mut deltas = Vec::new();
    for entry in fs::read_dir(directory)? {
        let path = entry?.path();
        if let Some(name) = path.file_name().and_then(|s| s.to_str()) {
            if let Some(number) = name
                .strip_prefix("layout-")
                .and_then(|s| s.strip_suffix(".json"))
            {
                deltas.push((
                    number.parse::<u64>().context("invalid layout delta name")?,
                    path,
                ));
            }
        }
    }
    deltas.sort_unstable_by_key(|(sequence, _)| *sequence);
    Ok(deltas)
}

fn validate_identity(directory: &Path, state: &State) -> Result<()> {
    let meta = fs::metadata(directory.join("upper.data"))?;
    ensure!(
        matches!(state.version, 1 | 2 | 3 | 4)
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
        layout_revision: state.layout_revision,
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
    let mut state: State = read_sealed_state(&directory)?;
    validate_identity(&directory, &state)?;
    upgrade_layout(&mut state)?;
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
    fn compact_state_interns_identity_and_rejects_incompatible_records() -> Result<()> {
        let identity = UpperIdentity { owner: "shared-owner".into(), epoch: 2, device: 3, inode: 4 };
        let pages = (0..64).map(|n| (n * PAGE_SIZE, Receipt {
            identity: identity.clone(), logical: n * PAGE_SIZE, offset: Some((n + 1) * PAGE_SIZE),
            allocation_generation: 1, sequence: n + 1, layout_revision: n + 1,
        })).collect();
        let state = State { version: 4, identity, length: 64 * PAGE_SIZE, sequence: 64,
            layout_revision: 64, pages, seal_eof: None };
        let compact = serde_json::to_value(&state)?;
        assert_eq!(compact["version"], 4);
        let restored: State = serde_json::from_value(compact.clone())?;
        assert_eq!(restored.pages, state.pages);
        assert!(restored.pages.values().all(|p| Arc::ptr_eq(&p.identity.owner, &restored.identity.owner)));
        let mut legacy = compact.clone();
        legacy["version"] = 3.into();
        legacy["pages"] = serde_json::to_value(&state.pages)?;
        assert!(serde_json::to_vec(&compact)?.len() * 3 < serde_json::to_vec(&legacy)?.len());
        let restored: State = serde_json::from_value(legacy.clone())?;
        assert_eq!(restored.pages, state.pages);
        legacy["pages"]["0"]["identity"]["epoch"] = 9.into();
        assert!(serde_json::from_value::<State>(legacy).is_err());
        let mut wrong = compact;
        wrong["version"] = 3.into();
        assert!(serde_json::from_value::<State>(wrong.clone()).is_err());
        wrong["version"] = 5.into();
        assert!(serde_json::from_value::<State>(wrong).is_err());
        let delta = LayoutDelta { identity: state.identity, sequence: state.sequence,
            layout_revision: state.layout_revision, pages: state.pages.into_values().collect() };
        let compact = serde_json::to_value(&delta)?;
        assert_eq!(serde_json::from_value::<LayoutDelta>(compact.clone())?.pages, delta.pages);
        let mut legacy = compact;
        legacy.as_object_mut().unwrap().remove("version");
        legacy["pages"] = serde_json::to_value(&delta.pages)?;
        assert_eq!(serde_json::from_value::<LayoutDelta>(legacy.clone())?.pages, delta.pages);
        legacy["pages"][0]["identity"]["owner"] = "foreign".into();
        assert!(serde_json::from_value::<LayoutDelta>(legacy).is_err());
        Ok(())
    }

    #[test]
    fn shared_writeback_drains_epochs_and_isolates_errors() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let mut jobs = Vec::new();
        for epoch in 0..4 {
            let path = directory.path().join(format!("epoch-{epoch}"));
            File::create(&path)?.set_len(32 << 20)?;
            jobs.push(Arc::new(DataWriteback::with_mode(&path, "shared")?));
        }
        assert!(jobs.iter().all(|job| Arc::ptr_eq(
            job.executor.as_ref().unwrap(),
            jobs[0].executor.as_ref().unwrap()
        )));
        std::thread::scope(|scope| {
            for job in &jobs {
                scope.spawn(move || {
                    for _ in 0..100 {
                        job.nudge(0, 32 << 20).unwrap();
                    }
                    job.drain().unwrap();
                });
            }
        });
        for job in &jobs {
            assert!(job.calls.load(Ordering::Relaxed) >= 2);
            assert!(!job.job.pending.lock().unwrap().queued);
        }
        jobs[0].error.store(libc::EIO, Ordering::Release);
        assert!(jobs[0].drain().is_err());
        jobs.remove(0);
        jobs[0].nudge(0, 4096)?;
        jobs[0].drain()?;
        let off = DataWriteback::with_mode(&directory.path().join("epoch-0"), "off")?;
        off.nudge(0, 4096)?;
        off.drain()?;
        assert_eq!(off.calls.load(Ordering::Relaxed), 0);
        Ok(())
    }

    #[test]
    fn background_writeback_error_reaches_the_fence() -> Result<()> {
        let directory = tempfile::tempdir()?;
        tokio::runtime::Runtime::new()?.block_on(async {
            let mut upper =
                OverlayUpper::create(directory.path().join("upper"), "error", 1, 2 << 20, 256)
                    .await?;
            upper.write_pages_coalesced(0, &vec![7; 1 << 20]).await?;
            upper
                .data_writeback
                .as_ref()
                .unwrap()
                .error
                .store(libc::EIO, Ordering::Release);
            assert!(upper.flush().await.is_err());
            assert!(upper.write_pages_coalesced(0, &[9; 4096]).await.is_err());
            Ok(())
        })
    }

    #[test]
    fn compact_seal_recovers_exact_members_and_blocks_old_writer() -> Result<()> {
        let dir = tempfile::tempdir()?;
        tokio::runtime::Runtime::new()?.block_on(async {
            let mut u =
                OverlayUpper::create(dir.path().join("upper"), "compact", 1, 128 * PAGE_SIZE, 16)
                    .await?;
            u.write_pages_coalesced(0, &[7; PAGE_SIZE as usize]).await?;
            u.flush().await?;
            u.write_pages_coalesced(70 * PAGE_SIZE, &[0; PAGE_SIZE as usize])
                .await?;
            let fence = u.flush().await?;
            let expected = u.delta();
            let sealed = u.seal_compact(&fence).await?;
            assert!(sealed.pages.is_empty());
            assert!(fs::metadata(dir.path().join("upper/sealed.json"))?.len() < 1024);
            drop(u);
            assert!(OverlayUpper::reopen(dir.path().join("upper"), 16)
                .await
                .is_err());
            let recovered = recover_seal(dir.path().join("upper")).await?;
            assert_eq!(recovered.pages, expected);
            assert_eq!(recovered.fence.sequence, fence.sequence);
            assert_eq!(recovered.fence.identity, fence.identity);
            let reader =
                LSMTReadOnlyFile::open(Arc::new(LocalFile::open_ro(recovered.path)?)).await?;
            assert_eq!(
                reader.read_at(0, PAGE_SIZE as usize).await?.as_ref(),
                &[7; PAGE_SIZE as usize]
            );
            Ok(())
        })
    }

    #[test]
    fn coalesced_writes_preserve_cursor_and_existing_delivery_receipts() -> Result<()> {
        let directory = tempfile::tempdir()?;
        tokio::runtime::Runtime::new()?.block_on(async {
            let path = directory.path().join("upper");
            let mut upper = OverlayUpper::create(&path, "coalesced", 1, 4 * PAGE_SIZE, 1).await?;
            let identity = upper.identity().clone();
            upper
                .write_page(&identity, 0, &[1; PAGE_SIZE as usize])
                .await?;
            let cursor = upper.sequence();
            upper
                .write_pages_coalesced(0, &[2; 2 * PAGE_SIZE as usize])
                .await?;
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
                upper
                    .write_pages(
                        &identity,
                        first * PAGE_SIZE,
                        &vec![1; 256 * PAGE_SIZE as usize],
                    )
                    .await?;
                upper.drain(256);
            }
            upper.flush().await?;
            upper.compact_directory()?;
            let snapshot = fs::read(path.join("state.json"))?;
            let mut old_delta = None;
            for value in 0..140 {
                // New members exercise compaction; rewrites keep the slot.
                upper
                    .write_page(
                        &identity,
                        (512 + value) * PAGE_SIZE,
                        &[1; PAGE_SIZE as usize],
                    )
                    .await?;
                upper.drain(256);
                upper
                    .write_page(&identity, 0, &vec![(value % 2) as u8; PAGE_SIZE as usize])
                    .await?;
                let before = fs::read(path.join("state.json"))?;
                upper.flush().await?;
                assert_eq!(before, fs::read(path.join("state.json"))?);
                upper.compact_directory()?;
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
            assert_eq!(
                upper.state.pages[&0].allocation_generation,
                expected.allocation_generation
            );
            assert_eq!(upper.state.pages[&0].offset, expected.offset);
            assert_eq!(
                upper.read(0, PAGE_SIZE as usize).await?,
                vec![1; PAGE_SIZE as usize]
            );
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
                upper
                    .write_page(&identity, page * PAGE_SIZE, &[1; PAGE_SIZE as usize])
                    .await?;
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
            assert_eq!(upper.delta()[1].offset, original[1].offset);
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
            upper
                .write_page(&identity, 0, &[1; PAGE_SIZE as usize])
                .await?;
            upper.flush().await?;
            let original = fs::read(path.join("state.json"))?;
            for value in 2..=8 {
                upper
                    .write_page(&identity, 0, &[value; PAGE_SIZE as usize])
                    .await?;
                upper.flush().await?;
                assert_eq!(fs::read(path.join("state.json"))?, original);
            }
            let durable = upper.sequence();
            drop(upper);
            let mut upper = OverlayUpper::reopen(&path, 16).await?;
            assert!(upper.sequence() > durable);
            assert_eq!(
                upper.read(0, PAGE_SIZE as usize).await?,
                vec![8; PAGE_SIZE as usize]
            );
            // New slots extend the layout; their
            // newer state must take precedence over the previous small fence.
            upper
                .write_page(&identity, PAGE_SIZE, &[9; PAGE_SIZE as usize])
                .await?;
            upper
                .write_page(&identity, 0, &[0; PAGE_SIZE as usize])
                .await?;
            upper.flush().await?;
            let zero_sequence = upper.sequence();
            drop(upper);
            let mut upper = OverlayUpper::reopen(&path, 16).await?;
            assert!(upper.sequence() > zero_sequence);
            assert_eq!(
                upper.read(0, PAGE_SIZE as usize).await?,
                vec![0; PAGE_SIZE as usize]
            );
            assert_eq!(
                upper.read(PAGE_SIZE, PAGE_SIZE as usize).await?,
                vec![9; PAGE_SIZE as usize]
            );
            assert!(upper
                .delta()
                .iter()
                .any(|p| p.logical == 0 && p.offset.is_some()));
            upper
                .write_page(&identity, 0, &[10; PAGE_SIZE as usize])
                .await?;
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
            assert!(changes[1].offset.is_some());
            assert_eq!(upper.layout.order.len(), upper.chunk_count());
            assert_eq!(upper.layout.order.len(), 32);
            assert!(upper.delta_since(upper.sequence() + 1).is_err());
            let before = upper.sequence();
            upper.flush().await?;
            drop(upper);
            let mut upper = OverlayUpper::reopen(&path, 256).await?;
            // Reopen assigns the same recovery watermark to many pages. The
            // compatibility query must retain all of them, not one per seq.
            assert_eq!(upper.delta_since(before)?.len(), 2048);
            assert_eq!(upper.layout.order.len(), 32);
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
