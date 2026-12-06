//! Optional immutable inode hints, one 32-byte entry and at most four probes.
//! Missing/ineligible entries always use the authoritative ext4 + block tree.
use anyhow::{ensure, Context, Result};
use overlaybd::{index::Segment, shared_index::SharedIndex};
use serde_json::{json, Value};
use std::{collections::BTreeMap, fs::{self, File, OpenOptions}, io::Write,
    os::unix::fs::PermissionsExt, path::Path};

const PAGE: u64 = 4096;
const LIMIT: usize = 1 << 20;
const MAGIC: &[u8; 8] = b"IDAXSC01";

#[derive(Clone, Copy, Debug, PartialEq)]
struct Entry { ino: u64, generation: u32, slot: u16, offset: u64, pages: u32, tail: u32 }

fn hash(ino: u64, generation: u32) -> u64 {
    let mut x = ino ^ (u64::from(generation) << 32);
    x = (x ^ (x >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94d049bb133111eb);
    x ^ (x >> 31)
}

impl Entry {
    fn encode(self, row: &mut [u8]) {
        row[..8].copy_from_slice(&self.ino.to_le_bytes());
        row[8..12].copy_from_slice(&self.generation.to_le_bytes());
        row[12..14].copy_from_slice(&self.slot.to_le_bytes());
        row[14..16].copy_from_slice(&1u16.to_le_bytes());
        row[16..24].copy_from_slice(&self.offset.to_le_bytes());
        row[24..28].copy_from_slice(&self.pages.to_le_bytes());
        row[28..32].copy_from_slice(&self.tail.to_le_bytes());
    }
    fn decode(row: &[u8]) -> Self {
        Self { ino: u64::from_le_bytes(row[..8].try_into().unwrap()),
            generation: u32::from_le_bytes(row[8..12].try_into().unwrap()),
            slot: u16::from_le_bytes(row[12..14].try_into().unwrap()),
            offset: u64::from_le_bytes(row[16..24].try_into().unwrap()),
            pages: u32::from_le_bytes(row[24..28].try_into().unwrap()),
            tail: u32::from_le_bytes(row[28..32].try_into().unwrap()) }
    }
}

fn table(entries: impl Iterator<Item=Entry>, count: usize, generation: u64) -> (Vec<u8>, usize) {
    let slots = (count.saturating_mul(20).div_ceil(13)).max(128).next_power_of_two();
    let mut data = vec![0u8; 4096 + slots * 32];
    data[..8].copy_from_slice(MAGIC);
    data[8..16].copy_from_slice(&(slots as u64).to_le_bytes());
    data[16..24].copy_from_slice(&generation.to_le_bytes());
    let mut inserted = 0;
    for entry in entries {
        let start = hash(entry.ino, entry.generation) as usize;
        for probe in 0..4 {
            let at = 4096 + ((start + probe) & (slots - 1)) * 32;
            if data[at..at+8] == [0; 8] {
                entry.encode(&mut data[at..at+32]); inserted += 1; break;
            }
        }
    }
    data[24..32].copy_from_slice(&(inserted as u64).to_le_bytes());
    (data, inserted)
}

fn read(path: &Path, generation: u64) -> Result<Vec<Entry>> {
    let data = fs::read(path)?;
    ensure!(data.len() >= 8192 && &data[..8] == MAGIC, "sidecar header");
    let slots = u64::from_le_bytes(data[8..16].try_into()?);
    ensure!(slots.is_power_of_two() && slots <= (LIMIT * 2) as u64 &&
        data.len() as u64 == 4096 + slots * 32 &&
        u64::from_le_bytes(data[16..24].try_into()?) == generation, "sidecar geometry/root");
    Ok(data[4096..].chunks_exact(32).map(Entry::decode).filter(|e| e.ino != 0).collect())
}

fn resolve(index: &SharedIndex, file: &Value) -> Result<Option<Entry>> {
    let ino = file["ino"].as_u64().context("sidecar inode")?;
    let generation = u32::try_from(file["generation"].as_u64().context("inode generation")?)?;
    let size = file["size"].as_u64().context("inode size")?;
    if ino == 0 || size < PAGE || size > u64::from(u32::MAX) * PAGE { return Ok(None); }
    let bytes = size.div_ceil(PAGE) * PAGE;
    let extents = file["extents"].as_array().context("file layout")?;
    let mut covered = 0;
    let mut first: Option<(u16, u64)> = None;
    for extent in extents {
        let logical = extent["logical"].as_u64().context("extent logical")?;
        let physical = extent["physical"].as_u64().context("extent physical")?;
        let length = extent["length"].as_u64().context("extent length")?;
        if logical != covered || (physical | length) % PAGE != 0 || !length.is_multiple_of(PAGE) {
            return Ok(None);
        }
        let length = length.min(bytes - covered);
        if length == 0 || length / 512 > u64::from(u32::MAX) { return Ok(None); }
        let mut runs = Vec::new();
        index.query(Segment::new(physical / 512, (length / 512) as u32), &mut runs)?;
        let mut done = 0;
        for run in runs {
            if run.zeroed || run.offset() * 512 != physical + done { return Ok(None); }
            let offset = run.moffset * 512;
            match first {
                None => { if offset % PAGE != 0 { return Ok(None); } first = Some((u16::from(run.tag), offset)); }
                Some((slot, start)) if slot == u16::from(run.tag) && offset == start + covered + done => {}
                _ => return Ok(None),
            }
            done += u64::from(run.length()) * 512;
        }
        if done != length { return Ok(None); }
        covered += length;
        if covered == bytes { break; }
    }
    if covered != bytes { return Ok(None); }
    Ok(first.map(|(slot, offset)| Entry { ino, generation, slot, offset,
        pages: (bytes/PAGE) as u32, tail: (size%PAGE) as u32 }))
}

pub fn compile(index: &SharedIndex, files: &[Value], parent: Option<&Path>) -> Result<Value> {
    let path = index.path.with_extension("sidecar");
    if path.exists() {
        return Ok(json!({"path":path,"bytes":fs::metadata(&path)?.len(),"reused":true}));
    }
    let mut entries = BTreeMap::new();
    if let Some(parent) = parent.filter(|p| p.with_extension("sidecar").is_file()) {
        let old = SharedIndex::open(parent)?;
        for entry in read(&parent.with_extension("sidecar"), old.root.generation)? {
            let slot = usize::from(entry.slot);
            // A block source slot can be reused after its last reference leaves.
            if old.root.sources.get(slot) == index.root.sources.get(slot) {
                entries.insert(entry.ino, entry);
            }
        }
    }
    for file in files {
        entries.remove(&file["ino"].as_u64().context("changed inode")?);
        if let Some(entry) = resolve(index, file)? { entries.insert(entry.ino, entry); }
    }
    ensure!(entries.len() <= LIMIT, "sidecar entry bound");
    let eligible = entries.len();
    let (data, inserted) = table(entries.into_values(), eligible, index.root.generation);
    let temporary = path.with_extension("sidecar.pending");
    let mut output = OpenOptions::new().create_new(true).write(true).open(&temporary)?;
    output.write_all(&data)?;
    output.set_permissions(fs::Permissions::from_mode(0o444))?;
    output.sync_all()?;
    fs::rename(&temporary, &path)?;
    File::open(path.parent().context("sidecar directory")?)?.sync_all()?;
    Ok(json!({"path":path,"bytes":data.len(),"entries":inserted,"eligible":eligible,
        "probe_overflow":eligible-inserted,"changed_files":files.len(),"payload_copy_bytes":0}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bounded_table_preserves_identity_and_exact_size() {
        let entries: Vec<_> = (1..=10000).map(|ino| Entry {ino,generation:17,slot:2,
            offset:ino*PAGE,pages:3,tail:19}).collect();
        let (data, count) = table(entries.iter().copied(), entries.len(), 7);
        assert!(count > 8500);
        assert_eq!(data.len(), 4096 + 16384 * 32);
        for entry in entries {
            let start = hash(entry.ino, entry.generation) as usize;
            let found = (0..4).map(|n| { let at=4096+((start+n)&16383)*32;
                Entry::decode(&data[at..at+32]) }).find(|e| e.ino == entry.ino);
            if let Some(found) = found { assert_eq!(found, entry); }
        }
    }
}

/// Before the catalog starts tracking writes, the mount may have modified disk
/// blocks. Check only immutable metadata against those current upper ranges;
/// no inode opens or filesystem scan. Unsafe hints simply stay unavailable.
pub fn available(index: &SharedIndex, mutable: &[overlaybd::index::SegmentMapping]) -> Result<bool> {
    let path = index.path.with_extension("sidecar");
    if !path.is_file() { return Ok(false); }
    if mutable.is_empty() { return Ok(true); }
    let mut changed = Vec::new();
    for m in mutable { index.query(m.segment, &mut changed)?; }
    let entries = read(&path, index.root.generation)?;
    Ok(!entries.iter().any(|e| changed.iter().any(|m| !m.zeroed &&
        u16::from(m.tag) == e.slot && e.offset < m.mend()*512 &&
        m.moffset*512 < e.offset + u64::from(e.pages)*PAGE)))
}
