//! Hash raw memory commits as they are written. No digest is inherited over
//! serialization or trusted after a change of source. Compressed formats and
//! repacked layer stacks use the original physical-file import.
use anyhow::{ensure, Result};
use async_trait::async_trait;
use overlaybd::dense_export::DenseLayerDigest;
use overlaybd::index_file::CommitArgs;
use std::fs::{self, File};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::sync::Arc;
use std::time::Instant;
use storage_util::{CompactBuffer, CompactWriter};
use tokio::sync::mpsc;
use tokio::task::JoinHandle;

use crate::digest::FileDigest;

pub(super) fn enabled() -> Result<bool> {
    match std::env::var("IDAX_RAM_STREAM_HASH").as_deref() {
        Ok("on") => Ok(true),
        Ok("off") | Err(std::env::VarError::NotPresent) => Ok(false),
        _ => anyhow::bail!("IDAX_RAM_STREAM_HASH must be on or off"),
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Version {
    dev: u64,
    ino: u64,
    size: u64,
    modified: (i64, i64),
    changed: (i64, i64),
}

impl Version {
    fn read(m: fs::Metadata) -> Option<Self> {
        m.is_file().then(|| Self {
            dev: m.dev(),
            ino: m.ino(),
            size: m.len(),
            modified: (m.mtime(), m.mtime_nsec()),
            changed: (m.ctime(), m.ctime_nsec()),
        })
    }
}

/// This receipt is only passed from a live capture to its own repository
/// request, never written to disk or looked up by a user-controlled name.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Receipt {
    version: Version,
    digest: FileDigest,
    hash_ns: u64,
    tail_ns: u64,
}

impl Receipt {
    pub(crate) fn verified(&self, path: &Path) -> Option<&FileDigest> {
        let current = Version::read(fs::metadata(path).ok()?)?;
        (current == self.version && current.size == self.digest.size).then_some(&self.digest)
    }
}

struct Chunk {
    offset: u64,
    len: usize,
    buffer: Box<dyn CompactBuffer>,
}

struct OrderedWriter {
    output: Arc<dyn CompactWriter>,
    tx: mpsc::Sender<Chunk>,
}

#[async_trait]
impl CompactWriter for OrderedWriter {
    async fn alloc_buffer(&self) -> Result<Box<dyn CompactBuffer>> {
        self.output.alloc_buffer().await
    }

    fn buffer_size(&self) -> usize {
        self.output.buffer_size()
    }

    fn requires_ordered_writes(&self) -> bool {
        true
    }

    async fn write(&self, buffer: Box<dyn CompactBuffer>, offset: u64, len: usize) -> Result<()> {
        let bytes = AsRef::<[u8]>::as_ref(buffer.as_ref());
        ensure!(len <= bytes.len(), "invalid RAM commit buffer length");
        self.output.write_all_at(&bytes[..len], offset).await?;
        // A failed digest worker merely disables reuse. Never hide a failed
        // file write. The buffer is moved, without copying the RAM body.
        let _ = self
            .tx
            .send(Chunk {
                offset,
                len,
                buffer,
            })
            .await;
        Ok(())
    }

    async fn finalize(&self) -> Result<()> {
        self.output.finalize().await
    }
}

pub(super) struct Stream {
    file: File,
    task: JoinHandle<Option<(FileDigest, u64)>>,
}

impl Stream {
    pub(super) fn start(args: &mut CommitArgs, temp: &Path) -> Option<Self> {
        let file = File::open(temp).ok()?;
        // Limit buffered RAM to 16 ordinary compaction chunks (512 KiB).
        // The default CompactWriter::write_all_at also sends the header,
        // padded index and trailer through this same checked byte stream.
        let (tx, mut rx) = mpsc::channel::<Chunk>(16);
        let task = tokio::task::spawn_blocking(move || {
            let mut sha = DenseLayerDigest::default();
            let mut hash_ns = 0;
            while let Some(chunk) = rx.blocking_recv() {
                let started = Instant::now();
                let bytes = AsRef::<[u8]>::as_ref(chunk.buffer.as_ref());
                sha.absorb(chunk.offset, &bytes[..chunk.len]).ok()?;
                hash_ns += started.elapsed().as_nanos() as u64;
            }
            let result = sha.descriptor();
            Some((
                FileDigest {
                    sha256: result.digest,
                    size: result.size,
                },
                hash_ns,
            ))
        });
        args.writer = Arc::new(OrderedWriter {
            output: args.writer.clone(),
            tx,
        });
        Some(Self { file, task })
    }

    // Only called after compact_ram_to (including finalize) and atomic rename
    // have succeeded. A new name or truncated output cannot borrow this hash.
    pub(super) async fn finish(self) -> Option<Receipt> {
        let start = Instant::now();
        let version = Version::read(self.file.metadata().ok()?)?;
        let (digest, hash_ns) = self.task.await.ok()??;
        (digest.size == version.size).then(|| Receipt {
            version,
            digest,
            hash_ns,
            tail_ns: start.elapsed().as_nanos() as u64,
        })
    }
}

#[derive(Default)]
pub(crate) struct PublishStats {
    pub ancestor_ns: u64,
    pub ancestor_bytes: u64,
    pub rehash_ns: u64,
    pub rehash_bytes: u64,
    pub reused_bytes: u64,
    pub store_ns: u64,
    pub sync_ns: u64,
}

impl PublishStats {
    pub(crate) fn record(
        &self,
        source: &Path,
        destination: &Path,
        receipt: Option<&Receipt>,
        started: Instant,
        memory_start: Instant,
    ) -> std::io::Result<()> {
        // Only persist numeric counters. Do not propagate local file paths,
        // source identifiers or other uncommitted capture metadata.
        let end = Instant::now();
        let mut values = serde_json::Map::new();
        for name in ["capture-timing.json", "ram-timing.json"] {
            let path = source.with_file_name(name);
            if let Some(serde_json::Value::Object(fields)) = fs::read(path)
                .ok()
                .and_then(|raw| serde_json::from_slice(&raw).ok())
            {
                values.extend(fields.into_iter().filter(|(k, v)| {
                    (k.ends_with("_ns")
                        || matches!(
                            k.as_str(),
                            "ram_dirty_bytes" | "ram_discarded_bytes" | "ram_zeroed_bytes"
                        ))
                        && v.is_u64()
                }));
            }
        }
        if values.is_empty() {
            return Ok(());
        }
        let counters = [
            (
                "artifact_publish_ns",
                end.duration_since(started).as_nanos() as u64,
            ),
            (
                "artifact_metadata_ns",
                memory_start.duration_since(started).as_nanos() as u64,
            ),
            (
                "ram_publish_ns",
                end.duration_since(memory_start).as_nanos() as u64,
            ),
            ("ram_ancestor_ns", self.ancestor_ns),
            ("ram_ancestor_bytes", self.ancestor_bytes),
            ("ram_rehash_ns", self.rehash_ns),
            ("ram_rehash_bytes", self.rehash_bytes),
            ("ram_reused_bytes", self.reused_bytes),
            ("ram_store_ns", self.store_ns),
            ("ram_sync_ns", self.sync_ns),
            ("ram_stream_bytes", receipt.map_or(0, |r| r.digest.size)),
            ("ram_stream_hash_ns", receipt.map_or(0, |r| r.hash_ns)),
            ("ram_stream_tail_ns", receipt.map_or(0, |r| r.tail_ns)),
        ];
        values.extend(counters.into_iter().map(|(k, v)| (k.to_owned(), v.into())));
        fs::write(
            destination.join("capture-timing.json"),
            serde_json::Value::Object(values).to_string(),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use overlaybd::backend::local::LocalFile;
    use overlaybd::index::SegmentMapping;
    use overlaybd::index_file::compact_ram_to;
    use overlaybd::virtual_file::VirtualFile;

    #[tokio::test]
    async fn ram_publish_hashes_final_raw_bytes_including_zero_index_and_trailer() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let src = Arc::new(LocalFile::new(dir.path().join("src"))?);
        let mut data = vec![0x55; 1024 * 1024];
        data[4096..8192].fill(0);
        src.write_at(0, &data).await?;
        for pack in [false, true] {
            let temp = dir.path().join("commit.tmp");
            let dest = dir.path().join("commit");
            let mut args = CommitArgs::new(Arc::new(LocalFile::new(&temp)?));
            args.concurrency = 32;
            let stream = Stream::start(&mut args, &temp).unwrap();
            let mappings = [
                SegmentMapping::new(0, 1024, 0, false, 0),
                SegmentMapping::new(1024, 8, 0, true, 0),
                SegmentMapping::new(1040, 1008, 1040, false, 0),
            ];
            compact_ram_to(&[src.clone()], &mappings, data.len() as u64, args, pack).await?;
            fs::rename(&temp, &dest)?;
            let receipt = stream.finish().await.unwrap();
            assert_eq!(
                receipt.verified(&dest),
                Some(&FileDigest::describe_blocking(&dest)?)
            );
            // An unrelated file of identical length cannot use the receipt.
            fs::copy(&dest, &temp)?;
            assert!(receipt.verified(&temp).is_none());
            fs::write(&dest, b"incomplete")?;
            assert!(receipt.verified(&dest).is_none());
        }
        Ok(())
    }

    #[tokio::test]
    async fn ram_publish_rejects_missing_prefix_even_with_matching_length() -> Result<()> {
        let file = tempfile::NamedTempFile::new()?;
        let mut args = CommitArgs::new(Arc::new(LocalFile::new(file.path())?));
        let stream = Stream::start(&mut args, file.path()).unwrap();
        args.writer.write_all_at(b"tail", 4).await?;
        args.writer.write_all_at(b"head", 0).await?;
        drop(args);
        assert!(stream.finish().await.is_none());
        Ok(())
    }
}
