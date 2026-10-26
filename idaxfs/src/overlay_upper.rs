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
    collections::BTreeMap,
    fs::{self, File, OpenOptions},
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::Arc,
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

pub struct OverlayUpper {
    directory: PathBuf,
    file: Option<LSMTFile>,
    state: State,
    /// Coalesced bounded delivery queue; the epoch delta survives draining it.
    pending: BTreeMap<u64, Receipt>,
    capacity: usize,
    durable_sequence: u64,
    failed: bool,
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
        let mut info = LayerInfo::new(data, Some(index), length);
        info.rw_layout = RwLayout::HybridLogStructured;
        let file = create_file_rw(info).await?;
        let meta = fs::metadata(directory.join("upper.data"))?;
        let state = State {
            version: 1,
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
            state,
            pending: BTreeMap::new(),
            capacity: queue_capacity,
            durable_sequence: 0,
            failed: false,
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
        ensure!(identity == self.identity(), "stale upper identity");
        ensure!(
            logical % PAGE_SIZE == 0
                && logical < self.state.length
                && bytes.len() == PAGE_SIZE as usize,
            "write must be one complete aligned device page"
        );
        ensure!(
            self.pending.contains_key(&logical) || self.pending.len() < self.capacity,
            "receipt queue full; drain before submitting more pages"
        );
        let sequence = self
            .state
            .sequence
            .checked_add(1)
            .context("sequence exhausted")?;
        let zero = bytes.iter().all(|b| *b == 0);
        let file = self.writable()?;
        let result = if zero {
            file.discard_range(logical, PAGE_SIZE).await
        } else {
            file.write_at(logical, bytes).await.and_then(|n| {
                ensure!(n == bytes.len(), "short OverlayBD page write");
                Ok(())
            })
        };
        if let Err(error) = result {
            self.failed = true;
            return Err(error);
        }
        // Query only this completed write, never the historical merged index.
        // The upper is private, so no other writer can change its allocation.
        let index = file.index();
        let index = index.read().await;
        let mut mappings = Vec::new();
        index
            .upper
            .lookup(Segment::new(logical / 512, 8), &mut mappings);
        ensure!(
            mappings.len() == 1
                && mappings[0].length() == 8
                && (mappings[0].zeroed || mappings[0].moffset % 8 == 0),
            "fragmented runtime page"
        );
        let offset = (!mappings[0].zeroed).then_some(mappings[0].moffset * 512);
        drop(index);
        let previous = self.state.pages.get(&logical);
        let allocation_generation = match previous {
            Some(p) if p.offset == offset => p.allocation_generation,
            Some(p) => p
                .allocation_generation
                .checked_add(1)
                .context("allocation generation exhausted")?,
            None => 1,
        };
        let receipt = Receipt {
            identity: self.identity().clone(),
            logical,
            allocation_generation,
            sequence,
            offset,
        };
        self.state.sequence = sequence;
        self.state.pages.insert(logical, receipt.clone());
        self.pending.insert(logical, receipt.clone());
        Ok(receipt)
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
        if let Err(error) = self.writable()?.sync().await {
            self.failed = true;
            return Err(error);
        }
        write_json(&self.directory.join("state.json"), &self.state)?;
        self.durable_sequence = self.sequence();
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
        ensure!(
            state.seal_eof.is_none(),
            "seal intent exists; forward recovery required"
        );
        let file = open_writer(&directory).await?;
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
            durable_sequence: 0,
            state,
            pending: BTreeMap::new(),
            capacity: queue_capacity,
            failed: false,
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
            durable_sequence: state.sequence,
            state,
            pending: BTreeMap::new(),
            capacity,
            failed: false,
            _owner: lock,
        })
    }
}

fn validate_identity(directory: &Path, state: &State) -> Result<()> {
    let meta = fs::metadata(directory.join("upper.data"))?;
    ensure!(
        state.version == 1
            && meta.dev() == state.identity.device
            && meta.ino() == state.identity.inode,
        "upper identity changed"
    );
    Ok(())
}

async fn open_writer(directory: &Path) -> Result<LSMTFile> {
    open_file_rw(
        Arc::new(LocalFile::open_rw(directory.join("upper.data"), false)?),
        Some(Arc::new(LocalFile::open_rw(
            directory.join("upper.index"),
            false,
        )?)),
    )
    .await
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
        let file = open_writer(&directory).await?;
        file.close_seal().await?;
        file.sync().await?;
        drop(file);
    }
    finish_seal(&directory, &state).await
}
