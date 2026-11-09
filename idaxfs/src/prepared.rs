//! One unpublished epoch: range deltas, durable nodes and source ownership.
use crate::{
    catalog::{Layer, LayerCatalog},
    durable::{read_json, write_json},
    repository::{PreparedView, ViewRepository},
    view::{Address, ViewIndex},
    PAGE_SIZE,
};
use anyhow::{ensure, Context, Result};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    fs,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    sync::Arc,
    time::Instant,
};

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Identity {
    pub owner: String,
    pub epoch: u64,
    pub device: u64,
    pub inode: u64,
}
#[derive(Clone, Deserialize, Serialize)]
pub struct Run {
    pub first: u32,
    pub pages: u32,
    pub offset: Option<u64>,
}
#[derive(Clone, Deserialize, Serialize)]
pub struct Chunk {
    pub logical: u64,
    pub revision: u64,
    pub members: u64,
    pub runs: Vec<Run>,
}
#[derive(Clone, Serialize, Deserialize)]
struct Record {
    identity: Identity,
    base: String,
    upper: PathBuf,
    revision: u64,
    root: serde_json::Value,
    appended_nodes: usize,
    prepare_calls: u64,
    pages: u64,
    journal: u64,
}
#[derive(Serialize, Deserialize)]
struct Journal {
    identity: Identity,
    from: u64,
    revision: u64,
    previous: u64,
    chunks: Vec<Chunk>,
}
pub struct Candidate {
    chunks: BTreeMap<u64, Chunk>,
    record: Record,
    source: Arc<Layer>,
    view: ViewIndex,
    held: Option<PreparedView>,
    owners: BTreeMap<u64, u64>,
    record_path: Option<PathBuf>,
}
impl Candidate {
    fn reference(identity: &Identity) -> String {
        format!(
            "prepared:{}:{}:{}:{}",
            identity.owner, identity.epoch, identity.device, identity.inode
        )
    }
    pub fn create(
        catalog: &LayerCatalog,
        base: &str,
        view: ViewIndex,
        identity: Identity,
        upper: &Path,
    ) -> Result<Self> {
        ensure!(
            view.is_prepared(),
            "prepare the base before creating a candidate"
        );
        let meta = fs::metadata(upper)?;
        ensure!(
            (meta.dev(), meta.ino()) == (identity.device, identity.inode),
            "candidate source identity changed"
        );
        let source = Arc::new(catalog.reserve_layer(&Self::reference(&identity), upper)?);
        Ok(Self {
            record: Record {
                identity,
                base: base.into(),
                upper: upper.into(),
                revision: 0,
                root: serde_json::Value::Null,
                appended_nodes: 0,
                prepare_calls: 0,
                pages: 0,
                journal: 0,
            },
            chunks: BTreeMap::new(),
            source,
            view,
            held: None,
            owners: BTreeMap::new(),
            record_path: None,
        })
    }
    pub fn view(&self) -> &ViewIndex {
        &self.view
    }
    pub fn identity(&self) -> &Identity {
        &self.record.identity
    }
    pub fn revision(&self) -> u64 {
        self.record.revision
    }
    pub fn advance(
        &mut self,
        repo: &ViewRepository,
        base: &str,
        from: u64,
        revision: u64,
        chunks: Vec<Chunk>,
        record: &Path,
    ) -> Result<serde_json::Value> {
        let _transaction = repo.transaction()?;
        ensure!(
            base == self.record.base && from == self.revision() && revision >= from,
            "candidate cursor mismatch"
        );
        if revision == from {
            ensure!(chunks.is_empty(), "unchanged layout has chunks");
            if self.held.is_none() {
                let (held, stats) = repo.prepare_view(&self.view, &self.source)?;
                self.record.root = serde_json::from_slice(held.root_record())?;
                self.record.appended_nodes += stats.index.appended_nodes;
                self.record.prepare_calls += 1;
                repo.track_prepared(record, true)?;
                write_json(record, &self.record)?;
                self.held = Some(held);
                self.record_path = Some(record.into());
            }
            return self.description(record);
        }
        let meta = fs::metadata(&self.record.upper)?;
        ensure!(
            (meta.dev(), meta.ino()) == (self.identity().device, self.identity().inode),
            "candidate inode changed"
        );
        let mut changes = BTreeMap::new();
        let mut owners = BTreeMap::new();
        let mut previous = from;
        for chunk in &chunks {
            ensure!(
                chunk.logical % (64 * PAGE_SIZE) == 0
                    && chunk.revision > previous
                    && chunk.revision <= revision,
                "invalid chunk cursor"
            );
            previous = chunk.revision;
            let old = self.chunks.get(&chunk.logical).map_or(0, |c| c.members);
            ensure!(
                chunk.members != 0 && chunk.members & old == old,
                "candidate lost members"
            );
            let mut mask = 0u64;
            let mut end = 0;
            for run in &chunk.runs {
                ensure!(
                    run.first < 64
                        && run.first >= end
                        && run.pages > 0
                        && run.pages <= 64 - run.first,
                    "invalid candidate run"
                );
                end = run.first + run.pages;
                for page in run.first..end {
                    mask |= 1u64 << page;
                    let logical = chunk.logical + u64::from(page) * PAGE_SIZE;
                    let offset = run
                        .offset
                        .context("candidate needs stable physical slots")?
                        .checked_add(u64::from(page - run.first) * PAGE_SIZE)
                        .context("slot overflow")?;
                    ensure!(
                        logical < self.view.len()
                            && offset % PAGE_SIZE == 0
                            && offset >= PAGE_SIZE
                            && offset <= meta.len()
                            && PAGE_SIZE <= meta.len() - offset,
                        "candidate range exceeds source"
                    );
                    let address = Address::Layer {
                        id: self.source.record().id,
                        offset,
                    };
                    ensure!(
                        self.owners.get(&offset).is_none_or(|v| *v == logical)
                            && owners.insert(offset, logical).is_none(),
                        "physical slot has multiple owners"
                    );
                    if old & (1u64 << page) != 0 {
                        ensure!(
                            self.view.lookup(logical, PAGE_SIZE)?[0].address == address,
                            "stable member moved"
                        );
                    } else {
                        ensure!(
                            changes.insert(logical, address).is_none(),
                            "duplicate member"
                        );
                    }
                }
            }
            ensure!(mask == chunk.members, "candidate membership mismatch");
        }
        ensure!(previous == revision, "candidate stream incomplete");
        let added = changes.len() as u64;
        let apply_start = Instant::now();
        let next = self
            .view
            .apply_pages(&changes.into_iter().collect::<Vec<_>>())?;
        let apply_ms = apply_start.elapsed().as_secs_f64() * 1000.0;
        let (held, stats) = repo.prepare_view(&next, &self.source)?;
        let publish_start = Instant::now();
        let mut updated = self.record.clone();
        updated.revision = revision;
        updated.appended_nodes += stats.index.appended_nodes;
        updated.prepare_calls += 1;
        updated.root = serde_json::from_slice(held.root_record())?;
        updated.pages += added;
        // Append names survive a fresh cursor bootstrap; the old root continues to
        // reference its own chain until the replacement record is durable.
        let mut journal_id = self.record.journal + 1;
        while Self::journal_path(record, journal_id).exists() {
            journal_id += 1;
        }
        let journal = Journal {
            identity: self.identity().clone(),
            from,
            revision,
            previous: self.record.journal,
            chunks,
        };
        updated.journal = journal_id;
        repo.track_prepared(record, true)?;
        write_json(&Self::journal_path(record, journal_id), &journal)?;
        write_json(record, &updated)?;
        self.record = updated;
        for chunk in journal.chunks {
            self.chunks.insert(chunk.logical, chunk);
        }
        self.owners.extend(owners);
        self.view = next;
        self.held = Some(held);
        self.record_path = Some(record.into());
        let mut result = self.description(record)?;
        result["metrics"] = serde_json::json!({"apply_ms":apply_ms,"index":stats.index,
            "root_publish_ms":publish_start.elapsed().as_secs_f64()*1000.0});
        Ok(result)
    }
    pub fn reopen(catalog: &LayerCatalog, repo: &ViewRepository, path: &Path) -> Result<Self> {
        let _transaction = repo.transaction()?;
        let record: Record = read_json(path)?;
        let source =
            Arc::new(catalog.reserve_layer(&Self::reference(&record.identity), &record.upper)?);
        let view = repo.load_prepared(&serde_json::to_vec(&record.root)?)?;
        let (held, _) = repo.prepare_view(&view, &source)?;
        let mut chain = Vec::new();
        let mut cursor = record.revision;
        let mut journal_id = record.journal;
        while cursor != 0 {
            let delta: Journal = read_json(&Self::journal_path(path, journal_id))?;
            ensure!(
                delta.identity == record.identity
                    && delta.revision == cursor
                    && delta.from < cursor,
                "invalid candidate journal"
            );
            ensure!(delta.previous < journal_id, "candidate journal cycle");
            journal_id = delta.previous;
            cursor = delta.from;
            chain.push(delta);
        }
        ensure!(journal_id == 0, "candidate journal has extra prefix");
        let mut chunks = BTreeMap::new();
        for delta in chain.into_iter().rev() {
            for chunk in delta.chunks {
                chunks.insert(chunk.logical, chunk);
            }
        }
        let mut owners = BTreeMap::new();
        for run in Self::runs(&chunks)? {
            for n in 0..run[1] / PAGE_SIZE {
                let logical = run[0] + n * PAGE_SIZE;
                let offset = run[3] + n * PAGE_SIZE;
                ensure!(
                    owners.insert(offset, logical).is_none(),
                    "duplicate prepared slot"
                );
                ensure!(
                    view.lookup(logical, PAGE_SIZE)?[0].address
                        == Address::Layer {
                            id: source.record().id,
                            offset
                        },
                    "prepared root differs from directory"
                );
            }
        }
        ensure!(
            owners.len() as u64 == record.pages,
            "incomplete prepared directory"
        );
        Ok(Self {
            record,
            chunks,
            source,
            view,
            held: Some(held),
            owners,
            record_path: Some(path.into()),
        })
    }
    pub fn description(&self, path: &Path) -> Result<serde_json::Value> {
        let source = self.source.record();
        Ok(
            serde_json::json!({"record":path, "identity":self.identity(), "layout_revision":self.revision(),
            "layer":source.id.0, "path":source.path, "pages":self.record.pages,
            "prepare_calls":self.record.prepare_calls, "prepared_nodes":self.record.appended_nodes,
            "metrics":{"apply_ms":0,"root_publish_ms":0,"index":crate::index_store::IndexStats::default()}}),
        )
    }
    pub fn publish(
        &self,
        catalog: &LayerCatalog,
        repo: &ViewRepository,
        name: &str,
        identity: &Identity,
        revision: u64,
        generation: u64,
    ) -> Result<serde_json::Value> {
        ensure!(
            self.identity() == identity && self.revision() == revision,
            "publication layout mismatch"
        );
        let started = Instant::now();
        catalog.activate_layer(&self.source)?;
        let register_ms = started.elapsed().as_secs_f64() * 1000.0;
        let started = Instant::now();
        let (_, _, stats) = repo.save_view_profiled(name, &self.view)?;
        ensure!(
            stats.index.appended_nodes == 0,
            "prepared publication appended nodes"
        );
        if let Some(path) = &self.record_path {
            repo.track_prepared(path, false)?;
        }
        let save_ms = started.elapsed().as_secs_f64() * 1000.0;
        let source = self.source.record();
        Ok(
            serde_json::json!({"version":3, "delta":true, "catalog":catalog.root(), "generation":generation,
            "length":self.view.len(), "sealed_layer":source.id.0, "view":name,
            "sources":[{"layer":source.id.0,"path":source.path,"device":identity.device,"inode":identity.inode}],
            "index_append_bytes":0,"body_copy_bytes":0,"save_detail":stats,
            "prepared_nodes":self.record.appended_nodes,"storage_ms":{"load":0,"register":register_ms,"apply":0,"save":save_ms}}),
        )
    }
    fn runs(chunks: &BTreeMap<u64, Chunk>) -> Result<Vec<[u64; 4]>> {
        let mut runs: Vec<[u64; 4]> = Vec::new();
        for chunk in chunks.values() {
            for run in &chunk.runs {
                let logical = chunk.logical + u64::from(run.first) * PAGE_SIZE;
                let length = u64::from(run.pages) * PAGE_SIZE;
                let offset = run.offset.context("missing stable slot")?;
                if let Some(last) = runs
                    .last_mut()
                    .filter(|r| r[0] + r[1] == logical && r[3] + r[1] == offset)
                {
                    last[1] += length;
                } else {
                    runs.push([logical, length, 0, offset]);
                }
            }
        }
        Ok(runs)
    }
    pub fn manifest(&self, catalog: &LayerCatalog, generation: u64) -> Result<serde_json::Value> {
        let s = self.source.record();
        Ok(
            serde_json::json!({"version":2,"delta":true,"catalog":catalog.root(),"generation":generation,
            "length":self.view.len(),"sealed_layer":s.id.0,"extents":Self::runs(&self.chunks)?,
            "sources":[{"layer":s.id.0,"path":s.path,"device":self.identity().device,"inode":self.identity().inode}]}),
        )
    }
    fn journal_path(record: &Path, revision: u64) -> PathBuf {
        record.with_file_name(format!(
            "{}.chunks-{revision:020}.json",
            record.file_name().unwrap().to_string_lossy()
        ))
    }
    pub fn cancel(self, catalog: &LayerCatalog, path: &Path) -> Result<()> {
        let id = self.source.record().id;
        drop(self);
        catalog.cancel_candidate(id)?;
        if path.exists() {
            let prefix = format!("{}.chunks-", path.file_name().unwrap().to_string_lossy());
            for entry in fs::read_dir(path.parent().context("record directory")?)? {
                let entry = entry?;
                if entry.file_name().to_string_lossy().starts_with(&prefix) {
                    fs::remove_file(entry.path())?;
                }
            }
            fs::remove_file(path)?;
            crate::durable::sync_dir(path.parent().context("record directory")?)?;
        }
        ViewRepository::new(catalog.clone())?.track_prepared(path, false)?;
        Ok(())
    }
}
