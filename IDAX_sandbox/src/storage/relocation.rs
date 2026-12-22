//! Per-run, per-source relocation hints. No body is owned by this directory.
//! A stale hint, an unlinked writer or a lost lock always costs a cache miss.
use super::*;
use std::{
    fs,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
};

#[derive(Default)]
pub struct CompactOptions {
    pub defer: bool,
    pub reuse_dir: Option<PathBuf>,
    pub trace: bool,
}

impl CompactOptions {
    pub fn from_env() -> Result<Self> {
        let flag = |name| match std::env::var(name).as_deref() {
            Ok("on") => Ok(true),
            Ok("off") | Err(std::env::VarError::NotPresent) => Ok(false),
            _ => bail!("{name} must be on or off"),
        };
        Ok(Self {
            defer: flag("IDAX_COMPACT_DEFER")?,
            reuse_dir: std::env::var_os("IDAX_COMPACT_REUSE_DIR").map(PathBuf::from),
            trace: flag("IDAX_DISCARD_TRACE")?,
        })
    }

    // Only postpone the first low-liveness transition. If the same body is
    // still live at the next natural seal, its parent's ratio is already low.
    pub(super) fn can_defer(
        &self,
        policy: &CompactPolicy,
        plan: &CompactPlan,
        root: &Root,
        previous: &Root,
    ) -> bool {
        self.defer
            && eligible(policy, plan, root)
            && plan.selected.iter().all(|&id| {
                let source = root.sources[id].as_ref().unwrap();
                fs::metadata(&source.path).is_ok_and(|s| s.nlink() > 1)
                    && previous
                        .sources
                        .get(id)
                        .and_then(Option::as_ref)
                        .is_some_and(|old| {
                            source == old
                                && previous.source_sectors[id] as f64 * 512.0 / old.bytes as f64
                                    >= policy.min_liveness
                        })
            })
    }
}

pub(super) fn eligible(policy: &CompactPolicy, plan: &CompactPlan, root: &Root) -> bool {
    policy.mode == "auto"
        && policy.selective
        && plan.reason == "low-liveness"
        && root.sources.iter().flatten().count() + 1 < policy.max_sources
        && root.nodes.iter().flatten().count() + 1 < policy.max_nodes
}

#[derive(Debug, Serialize)]
pub struct Before {
    slot: usize,
    identity: [u64; 2],
    generation: String,
    bytes: u64,
    sectors: u64,
}

pub(super) fn sources(root: &Root) -> Result<Vec<Before>> {
    root.sources
        .iter()
        .enumerate()
        .filter_map(|(slot, source)| {
            source.as_ref().map(|source| {
                Ok(Before {
                    slot,
                    identity: identity(&source.path)?,
                    generation: source.generation.clone(),
                    bytes: source.bytes,
                    sectors: root.source_sectors[slot],
                })
            })
        })
        .collect()
}

fn identity(path: &Path) -> Result<[u64; 2]> {
    let st = fs::symlink_metadata(path)?;
    ensure!(st.is_file(), "non-file compact source");
    Ok([st.dev(), st.ino()])
}

#[derive(Debug, Serialize)]
pub struct ReuseStats {
    pub(super) state: &'static str,
    wait_ns: u64,
    pub(super) reused_bytes: u64,
    record_bytes: u64,
}

impl ReuseStats {
    pub(super) fn new(enabled: bool) -> Self {
        Self {
            state: if enabled { "ineligible" } else { "off" },
            wait_ns: 0,
            reused_bytes: 0,
            record_bytes: 0,
        }
    }
}

#[derive(Serialize, Deserialize, PartialEq)]
struct Key {
    identity: [u64; 2],
    generation: String,
    bytes: u64,
}

#[derive(Serialize, Deserialize)]
struct Hint {
    old: Key,
    body: Source,
    identity: [u64; 2],
    // Sorted (old page, new page, length in pages). No logical addresses.
    runs: Vec<(u64, u64, u64)>,
}

const MAX_HINT: u64 = 4 << 20;

// Keep this exclusive file lock until the writer's *image* has committed.
// Different sources and different security domains never share a lock.
pub(super) struct Writer {
    file: File,
    key: Key,
}

impl Writer {
    pub(super) async fn acquire(
        directory: &Path,
        source: &Source,
        stats: &mut ReuseStats,
    ) -> Result<Self> {
        let dir = fs::symlink_metadata(directory)?;
        ensure!(
            directory.is_absolute()
                && dir.is_dir()
                && dir.mode() & 0o777 == 0o700
                && dir.uid() == unsafe { libc::geteuid() },
            "expected private relocation directory"
        );
        source.verify_body()?;
        let key = Key {
            identity: identity(&source.path)?,
            generation: source.generation.clone(),
            bytes: source.bytes,
        };
        let [dev, ino] = key.identity;
        let path = directory.join(format!("{dev}-{ino}-{}.moves", key.generation));
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .custom_flags(libc::O_NOFOLLOW)
            .mode(0o600)
            .open(path)?;
        let st = file.metadata()?;
        ensure!(
            st.is_file() && st.nlink() == 1 && st.uid() == dir.uid() && st.mode() & 0o077 == 0,
            "unsafe relocation record"
        );
        let tick = Instant::now();
        let file = tokio::task::spawn_blocking(move || {
            file.lock()?;
            Ok::<_, std::io::Error>(file)
        })
        .await??;
        stats.wait_ns = tick.elapsed().as_nanos() as u64;
        stats.state = "miss";
        Ok(Self { file, key })
    }

    // Hard-link before validating the destination. GC may have removed the
    // original link between lookup and link(), but cannot substitute a body.
    pub(super) fn lookup(
        &self,
        slot: u8,
        pages: &Pages,
        partial: &BTreeSet<(u8, u64)>,
        destination: &Path,
        min_liveness: f64,
    ) -> Result<Option<(Source, Vec<(u64, u64)>)>> {
        let len = self.file.metadata()?.len();
        if len == 0 {
            return Ok(None);
        }
        ensure!((5..=MAX_HINT).contains(&len), "invalid hint size");
        let mut data = vec![0; len as usize];
        self.file.read_exact_at(&mut data, 0)?;
        let (crc, payload) = data.split_at(4);
        ensure!(
            crc == crc32c::crc32c(payload).to_le_bytes(),
            "damaged relocation hint"
        );
        let hint: Hint = serde_json::from_slice(payload)?;
        ensure!(hint.old == self.key, "stale relocation source");
        let mut hits = Vec::new();
        let (mut old_end, mut new_end) = (1, 1);
        for (old, new, len) in hint.runs {
            ensure!(
                old >= old_end && new >= new_end && len != 0,
                "unordered relocation"
            );
            old_end = old.checked_add(len).context("old range overflow")?;
            new_end = new.checked_add(len).context("new range overflow")?;
            ensure!(
                old_end < self.key.bytes / PAGE as u64 && new_end < hint.body.bytes / PAGE as u64,
                "relocation exceeds file"
            );
            for (&key, _) in pages.range((slot, old)..(slot, old_end)) {
                if !partial.contains(&key) {
                    hits.push((key.1, new + (key.1 - old)));
                }
            }
        }
        // Avoid pinning another nearly-dead body for a tiny overlap.
        if hits.is_empty() || (hits.len() * PAGE) as f64 / (hint.body.bytes as f64) < min_liveness {
            return Ok(None);
        }
        fs::hard_link(&hint.body.path, destination)?;
        let verified = (|| {
            ensure!(
                identity(destination)? == hint.identity,
                "relocation inode changed"
            );
            let local = Source::body(destination)?;
            ensure!(
                local.bytes == hint.body.bytes && local.generation == hint.body.generation,
                "relocation generation changed"
            );
            Ok(Some((local, hits)))
        })();
        if verified.is_err() {
            let _ = fs::remove_file(destination);
        }
        verified
    }

    pub(super) fn stage(
        self,
        body: &Source,
        pages: &Pages,
        partial: &BTreeSet<(u8, u64)>,
    ) -> Result<Publication> {
        let mut runs = Vec::<(u64, u64, u64)>::new();
        for (&key, &target) in pages {
            let Some((_, sector)) = target else { continue };
            if partial.contains(&key) {
                continue;
            }
            let new = sector / 8;
            if let Some((old, output, len)) = runs.last_mut() {
                if *old + *len == key.1 && *output + *len == new {
                    *len += 1;
                    continue;
                }
            }
            runs.push((key.1, new, 1));
        }
        let hint = Hint {
            old: self.key,
            identity: identity(&body.path)?,
            body: body.clone(),
            runs,
        };
        let payload = serde_json::to_vec(&hint)?;
        ensure!(
            payload.len() as u64 + 4 <= MAX_HINT,
            "relocation hint too large"
        );
        Ok(Publication {
            file: self.file,
            payload,
        })
    }
}

pub(super) struct Publication {
    file: File,
    payload: Vec<u8>,
}

impl Publication {
    pub(super) fn commit(mut self, stats: &mut ReuseStats) {
        // This is a disposable hint, never a recovery root. Torn or missing
        // records fall back to a fresh compaction of the immutable input.
        let result = (|| -> std::io::Result<()> {
            self.file.set_len(0)?;
            self.file
                .write_all(&crc32c::crc32c(&self.payload).to_le_bytes())?;
            self.file.write_all(&self.payload)
        })();
        if result.is_ok() {
            stats.record_bytes = self.payload.len() as u64 + 4;
        } else {
            stats.state = "store-failed";
        }
    }
}
