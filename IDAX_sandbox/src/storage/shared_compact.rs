//! DAX-aware compaction: copy selected physical pages, retain every other inode.
use super::*;
use crate::{
    backend::local::LocalFile,
    io::virtual_file::VirtualFile,
    lsmt::format::{DiskSegmentMapping, HeaderTrailer},
};
use std::{
    collections::{BTreeMap, BTreeSet},
    time::Instant,
};
use zerocopy::{
    little_endian::{U32, U64},
    IntoBytes,
};
#[path = "relocation.rs"]
mod relocation;
pub use relocation::CompactOptions;

// (old slot, physical page) -> (new slot, physical sector), None for ZERO.
type Pages = BTreeMap<(u8, u64), Option<(u8, u64)>>;

#[derive(Clone, Debug)]
pub struct CompactPolicy {
    pub mode: String,
    pub selective: bool,
    pub max_sources: usize,
    pub max_nodes: usize,
    pub min_liveness: f64,
    pub min_reclaim_bytes: u64,
}
impl CompactPolicy {
    pub fn from_env() -> Result<Self> {
        fn setting<T: std::str::FromStr>(key: &str, default: &str) -> Result<T> {
            std::env::var(key)
                .unwrap_or_else(|_| default.into())
                .parse()
                .map_err(|_| anyhow::anyhow!("invalid {key}"))
        }
        let policy = Self {
            mode: std::env::var("IDAX_COMPACT_MODE").unwrap_or_else(|_| "auto".into()),
            selective: match std::env::var("IDAX_COMPACT_SELECTIVE").as_deref() {
                Ok("on") | Err(_) => true,
                Ok("off") => false,
                _ => bail!("IDAX_COMPACT_SELECTIVE must be on or off"),
            },
            max_sources: setting("IDAX_COMPACT_MAX_SOURCES", "24")?,
            max_nodes: setting("IDAX_COMPACT_MAX_NODES", "24")?,
            min_liveness: setting("IDAX_COMPACT_MIN_LIVENESS", "0.30")?,
            min_reclaim_bytes: setting("IDAX_COMPACT_MIN_RECLAIM_BYTES", "33554432")?,
        };
        policy.validate()?;
        Ok(policy)
    }
    fn validate(&self) -> Result<()> {
        ensure!(
            matches!(self.mode.as_str(), "auto" | "off" | "force"),
            "invalid compact mode"
        );
        ensure!(
            (4..=128).contains(&self.max_sources) && (4..=128).contains(&self.max_nodes),
            "compaction slot budgets must be 4..=128 (reserve publication slots)"
        );
        ensure!(
            self.min_liveness.is_finite() && (0.0..=1.0).contains(&self.min_liveness),
            "invalid liveness threshold"
        );
        Ok(())
    }
    pub fn select(&self, root: &Root) -> Result<Option<CompactPlan>> {
        self.validate()?;
        if self.mode == "off" {
            return Ok(None);
        }
        let sources = root.sources.iter().flatten().count();
        let nodes = root.nodes.iter().flatten().count();
        let mut suffix: Vec<_> = root
            .sources
            .iter()
            .enumerate()
            .skip(usize::from(root.protected_prefix))
            .filter_map(|(id, source)| {
                source.as_ref().map(|source| {
                    (
                        id,
                        root.source_sectors[id] * 512,
                        source.bytes,
                        source.path.clone(),
                    )
                })
            })
            .collect();
        suffix.sort_by(|a, b| {
            // Compare exact integer ratios; pathname is only a stable tie-break.
            ((a.1 as u128) * (b.2 as u128))
                .cmp(&((b.1 as u128) * (a.2 as u128)))
                .then_with(|| a.3.cmp(&b.3))
        });
        let low: Vec<_> = suffix
            .iter()
            .filter(|r| (r.1 as f64) / (r.2 as f64) < self.min_liveness)
            .collect();
        let dead: u64 = low.iter().map(|r| r.2.saturating_sub(r.1)).sum();
        let source_budget = sources >= self.max_sources;
        let node_budget = nodes >= self.max_nodes;
        let fragmented = !low.is_empty() && dead >= self.min_reclaim_bytes;
        if self.mode != "force" && !source_budget && !node_budget && !fragmented {
            return Ok(None);
        }
        let mut selected = BTreeSet::new();
        if !self.selective || self.mode == "force" && !fragmented && !source_budget {
            selected.extend(suffix.iter().map(|r| r.0));
        } else {
            if fragmented {
                selected.extend(low.iter().map(|r| r.0));
            }
            if source_budget {
                // Leave headroom for several captures instead of compacting on
                // every generation near the threshold.
                let needed = sources.saturating_sub(self.max_sources / 2) + 1;
                for row in &suffix {
                    if selected.len() >= needed {
                        break;
                    }
                    selected.insert(row.0);
                }
            }
        }
        let repack_nodes = node_budget || self.mode == "force";
        if selected.is_empty() && !repack_nodes {
            return Ok(None);
        }
        Ok(Some(CompactPlan {
            selected,
            repack_nodes,
            reason: if source_budget {
                "source-budget"
            } else if node_budget {
                "node-budget"
            } else if fragmented {
                "low-liveness"
            } else {
                "force"
            }
            .into(),
        }))
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct CompactPlan {
    pub selected: BTreeSet<usize>,
    pub repack_nodes: bool,
    pub reason: String,
}
#[derive(Debug, Serialize)]
pub struct CompactStats {
    pub plan: CompactPlan,
    pub pre_sources: Vec<relocation::Before>,
    pub reuse: relocation::ReuseStats,
    pub read_bytes: u64,
    pub copied_bytes: u64,
    pub live_bytes: u64,
    pub zero_bytes: u64,
    pub retired_file_bytes: u64,
    pub elapsed_ns: u64,
    pub sources_before: usize,
    pub sources_after: usize,
    pub nodes_before: usize,
    pub nodes_after: usize,
}

/// Own newly created files until the caller transfers them to durable image
/// publication. A failed compaction never changes or truncates an old root.
pub struct Compacted {
    pub index: Arc<SharedIndex>,
    pub stats: CompactStats,
    pub files: Vec<PathBuf>,
    committed: bool,
    publication: Option<relocation::Publication>,
}
impl Compacted {
    pub fn persist(&mut self) {
        self.committed = true;
    }
    // Called only after the image configuration's durable rename.
    pub fn publish_relocation(&mut self) {
        if let Some(publication) = self.publication.take() {
            publication.commit(&mut self.stats.reuse);
        }
    }
}
impl Drop for Compacted {
    fn drop(&mut self) {
        if !self.committed {
            for path in &self.files {
                let _ = std::fs::remove_file(path);
            }
        }
    }
}
struct Pending(Vec<PathBuf>);
impl Drop for Pending {
    fn drop(&mut self) {
        for path in &self.0 {
            let _ = std::fs::remove_file(path);
        }
    }
}

fn append_run(runs: &mut Vec<SegmentMapping>, mapping: SegmentMapping) {
    if let Some(last) = runs.last_mut() {
        if last.end() == mapping.offset()
            && last.zeroed == mapping.zeroed
            && last.tag == mapping.tag
            && (last.zeroed || last.mend() == mapping.moffset)
            && mapping.end() - last.offset() <= u32::MAX as u64
        {
            last.segment.length = (mapping.end() - last.offset()) as u32;
            return;
        }
    }
    runs.push(mapping);
}

impl SharedIndex {
    pub async fn compact_capture(
        &self,
        path: &Path,
        previous: Option<&Root>,
        policy: &CompactPolicy,
        options: &CompactOptions,
        boundary: impl FnMut(&str) -> Result<()>,
    ) -> Result<(Option<Compacted>, serde_json::Value)> {
        let mut decision = serde_json::json!({
            "defer":options.defer,"reuse":options.reuse_dir.is_some(),
            "trace":options.trace,"deferred":[],"deferred_live_bytes":0
        });
        let Some(plan) = policy.select(&self.root)? else {
            return Ok((None, decision));
        };
        if previous.is_some_and(|prev| options.can_defer(policy, &plan, &self.root, prev)) {
            let live: u64 = plan
                .selected
                .iter()
                .map(|&id| self.root.source_sectors[id] * 512)
                .sum();
            decision["deferred"] = serde_json::json!(plan.selected);
            decision["deferred_live_bytes"] = live.into();
            return Ok((None, decision));
        }
        let compacted = self
            .compact_impl(path, plan, Some(policy), options, boundary)
            .await?;
        Ok((Some(compacted), decision))
    }

    pub async fn compact_suffix(
        &self,
        path: &Path,
        plan: CompactPlan,
        boundary: impl FnMut(&str) -> Result<()>,
    ) -> Result<Compacted> {
        self.compact_impl(path, plan, None, &CompactOptions::default(), boundary)
            .await
    }

    async fn compact_impl(
        &self,
        path: &Path,
        plan: CompactPlan,
        policy: Option<&CompactPolicy>,
        options: &CompactOptions,
        mut boundary: impl FnMut(&str) -> Result<()>,
    ) -> Result<Compacted> {
        let started = Instant::now();
        ensure!(
            path.is_absolute() && !path.exists() && path != self.path,
            "compact destination must be new"
        );
        ensure!(
            !self.root.protected_prefix || !plan.selected.contains(&0),
            "base slot 0 is protected"
        );
        for id in &plan.selected {
            ensure!(
                self.root.sources.get(*id).is_some_and(Option::is_some),
                "compact source is not live"
            );
        }
        let parent = path.parent().context("compact parent")?;
        let body = parent.join(format!(
            "compact-{}-{}.data",
            self.root.generation,
            Uuid::new_v4()
        ));
        let pending_path = path.with_extension("pending");
        ensure!(
            !body.exists() && !pending_path.exists() && !path.with_extension("nodes").exists(),
            "compaction artifacts already exist"
        );
        let mut pending = Pending(vec![
            body.clone(),
            pending_path.clone(),
            path.with_extension("nodes"),
            path.to_owned(),
        ]);
        let pre_sources = relocation::sources(&self.root)?;
        // Query in bounded sector intervals: the image may exceed 2 TiB.
        let mut runs = Vec::new();
        let mut first = 0;
        while first < self.root.image_bytes / 512 {
            let count = (self.root.image_bytes / 512 - first).min(u32::MAX as u64) as u32;
            let mut batch = Vec::new();
            self.query(Segment::new(first, count), &mut batch)?;
            for mapping in batch {
                if !mapping.zeroed && plan.selected.contains(&(mapping.tag as usize)) {
                    runs.push(mapping);
                }
            }
            first += count as u64;
        }
        // Every distinct physical page is copied once, including sector-edge
        // fragments. Only the selected sectors are redirected in the radix tree.
        let mut pages = Pages::new();
        let mut partial = BTreeSet::new();
        for mapping in &runs {
            if mapping.moffset % 8 != 0 {
                partial.insert((mapping.tag, mapping.moffset / 8));
            }
            if mapping.mend() % 8 != 0 {
                partial.insert((mapping.tag, mapping.mend() / 8));
            }
            for page in mapping.moffset / 8..mapping.mend().div_ceil(8) {
                pages.insert((mapping.tag, page), None);
            }
        }
        let mut reuse = relocation::ReuseStats::new(options.reuse_dir.is_some());
        let mut shared = None;
        let mut writer = None;
        if let (Some(directory), Some(policy)) = (&options.reuse_dir, policy) {
            if plan.selected.len() == 1 && relocation::eligible(policy, &plan, &self.root) {
                let id = *plan.selected.first().unwrap();
                let source = self.root.sources[id].as_ref().unwrap();
                let link = parent.join(format!("compact-reused-{}.data", Uuid::new_v4()));
                match relocation::Writer::acquire(directory, source, &mut reuse).await {
                    Err(_) => reuse.state = "unavailable",
                    Ok(guard) => {
                        match guard.lookup(id as u8, &pages, &partial, &link, policy.min_liveness) {
                            Ok(Some((body, hits))) => {
                                pending.0.push(link);
                                let slot = self.root.free_source()? as u8;
                                reuse.reused_bytes = hits.len() as u64 * PAGE as u64;
                                reuse.state = "hit";
                                for (old, new) in hits {
                                    pages.insert((id as u8, old), Some((slot, new * 8)));
                                }
                                shared = Some((slot, body));
                            }
                            result => {
                                if result.is_err() {
                                    reuse.state = "stale";
                                }
                                writer = Some(guard);
                            }
                        }
                    }
                }
            }
        }
        let mut copied = 0u64;
        let read_bytes = pages.len() as u64 * PAGE as u64 - reuse.reused_bytes;
        let mut changes = Vec::new();
        let new_slot = if read_bytes == 0 {
            None
        } else if let Some((slot, _)) = &shared {
            Some(
                ((*slot as usize + 1)..256)
                    .find(|&id| self.root.sources.get(id).is_none_or(Option::is_none))
                    .context("no free compact difference slot")?,
            )
        } else {
            Some(self.root.free_source()?)
        };
        let mut output_file = None;
        let mut header = HeaderTrailer::new();
        if let Some(new_slot) = new_slot {
            ensure!(
                !self.root.protected_prefix || new_slot != 0,
                "compact output must not occupy base slot"
            );
            // Reserve the identity with O_EXCL before reopening for aligned I/O.
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&body)?;
            let output = LocalFile::builder()
                .create(false)
                .direct_io(true)
                .open(&body)?;
            header.size = U32::new(std::mem::size_of::<HeaderTrailer>() as u32);
            header.virtual_size = U64::new(self.root.image_bytes);
            header.set_header();
            header.set_data_file();
            header.set_uuid(&Uuid::new_v4());
            let mut bytes = vec![0u8; PAGE];
            bytes[..header.as_bytes().len()].copy_from_slice(header.as_bytes());
            ensure!(
                output.write_at(0, &bytes).await? == PAGE,
                "short compact header write"
            );
            let keys: Vec<_> = pages
                .iter()
                .filter_map(|(&key, target)| target.is_none().then_some(key))
                .collect();
            let mut n = 0;
            while n < keys.len() {
                let (tag, first) = keys[n];
                let mut end = n + 1;
                while end < keys.len()
                    && end - n < 256
                    && keys[end] == (tag, first + (end - n) as u64)
                {
                    end += 1;
                }
                let source = self.root.sources[tag as usize]
                    .as_ref()
                    .context("compact source")?;
                source.verify_body()?;
                let input = LocalFile::builder()
                    .write(false)
                    .create(false)
                    .direct_io(true)
                    .open(&source.path)?;
                let bytes = input.read_at(first * PAGE as u64, (end - n) * PAGE).await?;
                ensure!(bytes.len() == (end - n) * PAGE, "short compact body read");
                let mut packed = Vec::with_capacity(bytes.len());
                for (index, page) in bytes.chunks_exact(PAGE).enumerate() {
                    if page.iter().any(|b| *b != 0) {
                        pages.insert(
                            keys[n + index],
                            Some((
                                new_slot as u8,
                                (PAGE as u64 + copied + packed.len() as u64) / 512,
                            )),
                        );
                        packed.extend_from_slice(page);
                    }
                }
                if !packed.is_empty() {
                    ensure!(
                        output.write_at(PAGE as u64 + copied, &packed).await? == packed.len(),
                        "short compact body write"
                    );
                    copied += packed.len() as u64;
                }
                n = end;
            }
            output_file = Some(output);
        }
        let mut trace = if options.trace {
            let name = parent.join(format!("migration-{}.csv", self.root.generation));
            let file = OpenOptions::new()
                .create_new(true)
                .write(true)
                .open(&name)?;
            pending.0.push(name);
            let mut csv = std::io::BufWriter::new(file);
            writeln!(
                csv,
                "logical_sector,old_slot,old_sector,new_slot,new_sector,sectors,reused"
            )?;
            Some(csv)
        } else {
            None
        };
        for mapping in &runs {
            let mut sector = mapping.moffset;
            while sector < mapping.mend() {
                let count = (mapping.mend() - sector).min(8 - sector % 8) as u32;
                let target = pages[&(mapping.tag, sector / 8)];
                let logical = mapping.offset() + sector - mapping.moffset;
                let output = target.map(|(_, p)| p + sector % 8).unwrap_or(0);
                let tag = target.map(|(slot, _)| slot).unwrap_or(0);
                if let Some(csv) = &mut trace {
                    let new_id = target.map(|_| tag as i32).unwrap_or(-1);
                    let hit = shared
                        .as_ref()
                        .is_some_and(|(slot, _)| *slot as i32 == new_id);
                    writeln!(
                        csv,
                        "{logical},{},{sector},{new_id},{output},{count},{}",
                        mapping.tag,
                        u8::from(hit)
                    )?;
                }
                append_run(
                    &mut changes,
                    SegmentMapping::new(logical, count, output, target.is_none(), tag),
                );
                sector += count as u64;
            }
        }
        if let Some(mut csv) = trace {
            csv.flush()?;
        }
        if let (Some(output), Some(new_slot)) = (output_file, new_slot) {
            let mut disk = Vec::new();
            for mapping in &changes {
                // A reused body already has a sealed index. Its sectors are
                // redirected only in the new root, never in the private layer.
                if !mapping.zeroed && mapping.tag as usize != new_slot {
                    continue;
                }
                let mut offset = mapping.offset();
                while offset < mapping.end() {
                    let len = (mapping.end() - offset).min(Segment::MAX_LENGTH as u64) as u32;
                    let m = SegmentMapping::new(
                        offset,
                        len,
                        if mapping.zeroed {
                            0
                        } else {
                            mapping.moffset + offset - mapping.offset()
                        },
                        mapping.zeroed,
                        0,
                    );
                    disk.extend_from_slice(DiskSegmentMapping::from_memory(&m).as_bytes());
                    offset += len as u64;
                }
            }
            let count = disk.len() / std::mem::size_of::<DiskSegmentMapping>();
            disk.resize(disk.len().div_ceil(PAGE) * PAGE, 0);
            let index_offset = PAGE as u64 + copied;
            if !disk.is_empty() {
                ensure!(
                    output.write_at(index_offset, &disk).await? == disk.len(),
                    "short compact index write"
                );
            }
            header.set_trailer();
            header.set_sealed();
            header.index_offset = U64::new(index_offset);
            header.index_size = U64::new(count as u64);
            let mut bytes = vec![0u8; PAGE];
            bytes[..header.as_bytes().len()].copy_from_slice(header.as_bytes());
            ensure!(
                output
                    .write_at(index_offset + disk.len() as u64, &bytes)
                    .await?
                    == PAGE,
                "short compact trailer write"
            );
            std::fs::set_permissions(&body, std::fs::Permissions::from_mode(0o444))?;
        }
        let mut edit = Edit::new(self)?;
        if let Some((slot, source)) = shared {
            let id = slot as usize;
            edit.root
                .sources
                .resize(edit.root.sources.len().max(id + 1), None);
            edit.root.source_sectors.resize(edit.root.sources.len(), 0);
            edit.root.sources[id] = Some(source);
        }
        let mut publication = None;
        if let Some(id) = new_slot {
            edit.root
                .sources
                .resize(edit.root.sources.len().max(id + 1), None);
            edit.root.source_sectors.resize(edit.root.sources.len(), 0);
            let source = Source::body(&body)?;
            if let Some(writer) = writer.filter(|_| copied > 0) {
                match writer.stage(&source, &pages, &partial) {
                    Ok(record) => publication = Some(record),
                    Err(_) => reuse.state = "store-failed",
                }
            }
            edit.root.sources[id] = Some(source);
        }
        for mapping in &changes {
            let mut old = Vec::new();
            self.query(mapping.segment, &mut old)?;
            for old in old {
                if !old.zeroed {
                    edit.root.source_sectors[old.tag as usize] -= old.length() as u64;
                }
            }
            if !mapping.zeroed {
                edit.root.source_sectors[mapping.tag as usize] += mapping.length() as u64;
            }
            let replacement = if mapping.zeroed {
                ZERO
            } else {
                pointer(BODY, mapping.tag as usize, mapping.moffset)
            };
            edit.root.entry = edit.rewrite(
                edit.root.entry,
                edit.root.level,
                0,
                mapping.offset(),
                mapping.end(),
                replacement,
                mapping.offset(),
            )?;
        }
        if plan.repack_nodes {
            edit.pack_suffix_nodes()?;
        }
        edit.root.build.payload_copy_bytes = copied;
        let index = edit.finish(&pending_path)?;
        index.audit()?;
        for id in &plan.selected {
            ensure!(
                index.root.sources.get(*id).is_none_or(Option::is_none)
                    && index.root.source_sectors.get(*id).copied().unwrap_or(0) == 0,
                "compacted slot remains reachable"
            );
        }
        ensure!(
            !self.root.protected_prefix || index.root.sources.first() == self.root.sources.first(),
            "base source identity changed"
        );
        boundary("compact-files-written")?;
        for file in &pending.0 {
            if file.is_file() {
                File::open(file)?.sync_all()?;
            }
        }
        File::open(parent)?.sync_all()?;
        boundary("compact-before-publish")?;
        std::fs::rename(&pending_path, path)?;
        File::open(parent)?.sync_all()?;
        let index = SharedIndex::open(path)?;
        let stats = CompactStats {
            pre_sources,
            reuse,
            read_bytes,
            copied_bytes: copied,
            live_bytes: runs.iter().map(|m| m.length() as u64 * 512).sum(),
            zero_bytes: changes
                .iter()
                .filter(|m| m.zeroed)
                .map(|m| m.length() as u64 * 512)
                .sum(),
            retired_file_bytes: plan
                .selected
                .iter()
                .map(|n| self.root.sources[*n].as_ref().unwrap().bytes)
                .sum(),
            elapsed_ns: started.elapsed().as_nanos() as u64,
            sources_before: self.root.sources.iter().flatten().count(),
            sources_after: index.root.sources.iter().flatten().count(),
            nodes_before: self.root.nodes.iter().flatten().count(),
            nodes_after: index.root.nodes.iter().flatten().count(),
            plan,
        };
        pending.0.retain(|p| p.is_file());
        Ok(Compacted {
            index,
            stats,
            files: std::mem::take(&mut pending.0),
            committed: false,
            publication,
        })
    }
}

impl Edit<'_> {
    fn pack_suffix_nodes(&mut self) -> Result<()> {
        fn walk(edit: &mut Edit<'_>, entry: u64, packed: &mut Vec<Node>) -> Result<u64> {
            if entry & KIND != NODE || (edit.root.protected_prefix && slot(entry) == 0) {
                return Ok(entry);
            }
            let mut node = edit.read_node(entry)?;
            for child in &mut node {
                *child = walk(edit, *child, packed)?;
            }
            packed.push(node);
            Ok(pointer(NODE, edit.id, packed.len() as u64))
        }
        let mut packed = Vec::new();
        self.root.entry = walk(self, self.root.entry, &mut packed)?;
        for count in self
            .root
            .node_counts
            .iter_mut()
            .skip(usize::from(self.root.protected_prefix))
        {
            *count = 0;
        }
        ensure!(
            !self.root.protected_prefix || self.id != 0,
            "compact nodes must not overwrite base prefix"
        );
        self.root.node_counts[self.id] = packed.len() as u64;
        self.nodes = packed;
        Ok(())
    }
}
