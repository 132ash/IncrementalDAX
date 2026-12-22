// The raw RAM exporter owns a private, initially empty temporary file. Its
// header comes first, then disjoint writes may finish in any order. Read the
// file itself, never the producer buffers. A missing or invalid completion
// discards the receipt and leaves publication to the regular file hasher.
use std::collections::BTreeMap;
use std::os::unix::fs::FileExt;
use tokio::sync::oneshot;

const READ_SIZE: usize = 128 * 1024;
const MAX_GAPS: usize = 128;

#[derive(Default)]
struct Written {
    end: u64,
    pending: BTreeMap<u64, u64>,
}

impl Written {
    fn add(&mut self, mut start: u64, len: usize) -> Option<()> {
        let mut end = start.checked_add(len as u64)?;
        if len == 0 || start < self.end || (self.end == 0 && start != 0) {
            return None;
        }
        if let Some((&left, &last)) = self.pending.range(..=start).next_back() {
            if last > start {
                return None;
            }
            if last == start {
                self.pending.remove(&left);
                start = left;
            }
        }
        if let Some((&right, &last)) = self.pending.range(start..).next() {
            if right < end {
                return None;
            }
            if right == end {
                self.pending.remove(&right);
                end = last;
            }
        }
        if start == self.end {
            self.end = end;
        } else {
            self.pending.insert(start, end);
        }
        (self.pending.len() <= MAX_GAPS).then_some(())
    }
}

struct ObservedWriter {
    output: Arc<dyn CompactWriter>,
    tx: mpsc::Sender<(u64, usize)>,
}

#[async_trait]
impl CompactWriter for ObservedWriter {
    async fn alloc_buffer(&self) -> Result<Box<dyn CompactBuffer>> {
        self.output.alloc_buffer().await
    }

    fn buffer_size(&self) -> usize {
        self.output.buffer_size()
    }

    fn requires_ordered_writes(&self) -> bool {
        self.output.requires_ordered_writes()
    }

    async fn write(&self, buffer: Box<dyn CompactBuffer>, offset: u64, len: usize) -> Result<()> {
        self.output.write(buffer, offset, len).await?;
        let _ = self.tx.send((offset, len)).await;
        Ok(())
    }

    async fn write_all_at(&self, data: &[u8], offset: u64) -> Result<()> {
        self.output.write_all_at(data, offset).await?;
        let _ = self.tx.send((offset, data.len())).await;
        Ok(())
    }

    async fn finalize(&self) -> Result<()> {
        self.output.finalize().await
    }
}

fn physical_hash(file: File, mut rx: mpsc::Receiver<(u64, usize)>) -> Option<(FileDigest, u64)> {
    let mut sha = DenseLayerDigest::default();
    let mut written = Written::default();
    let mut buf = vec![0; READ_SIZE];
    let mut offset = 0;
    let mut hash_ns = 0;
    loop {
        let closed = match rx.blocking_recv() {
            Some((start, len)) => {
                written.add(start, len)?;
                false
            }
            None if written.end > 0 && written.pending.is_empty() => true,
            None => return None,
        };
        while offset < written.end {
            let len = (written.end - offset).min(READ_SIZE as u64) as usize;
            if !closed && len < READ_SIZE {
                break;
            }
            let start = Instant::now();
            file.read_exact_at(&mut buf[..len], offset).ok()?;
            sha.absorb(offset, &buf[..len]).ok()?;
            hash_ns += start.elapsed().as_nanos() as u64;
            offset += len as u64;
        }
        if closed {
            let result = sha.descriptor();
            return Some((
                FileDigest {
                    sha256: result.digest,
                    size: result.size,
                },
                hash_ns,
            ));
        }
    }
}

pub(super) struct Stream {
    file: File,
    task: oneshot::Receiver<Option<(FileDigest, u64)>>,
}

impl Stream {
    pub(super) fn start(args: &mut CommitArgs, temp: &Path) -> Option<Self> {
        let file = File::open(temp).ok()?;
        let initial = file.metadata().ok()?;
        if !initial.is_file() || initial.len() != 0 || initial.nlink() != 1 {
            return None;
        }
        let reader = file.try_clone().ok()?;
        // The queue holds only offset/length pairs. Give the reader a thread
        // of its own so a saturated Tokio file I/O pool cannot deadlock it.
        let (tx, rx) = mpsc::channel(512);
        let (done, task) = oneshot::channel();
        std::thread::Builder::new()
            .name("ram-readback".into())
            .spawn(move || {
                let _ = done.send(physical_hash(reader, rx));
            })
            .ok()?;
        args.writer = Arc::new(ObservedWriter {
            output: args.writer.clone(),
            tx,
        });
        Some(Self { file, task })
    }

    pub(super) async fn finish(self) -> Option<Receipt> {
        let start = Instant::now();
        let version = Version::read(self.file.metadata().ok()?)?;
        let (digest, hash_ns) = self.task.await.ok()??;
        let after = Version::read(self.file.metadata().ok()?)?;
        (digest.size == version.size && version == after).then(|| Receipt {
            version,
            digest,
            hash_ns,
            tail_ns: start.elapsed().as_nanos() as u64,
        })
    }
}

#[cfg(test)]
mod physical_tests {
    use super::*;
    use overlaybd::backend::local::LocalFile;

    #[test]
    fn ram_publish_merges_adjacent_completions_and_rejects_overlap() {
        let mut done = Written::default();
        for start in [0, 6, 2, 4, 7, 3, 5, 1] {
            assert!(done.add(start, 1).is_some());
        }
        assert_eq!(done.end, 8);
        assert!(done.pending.is_empty());
        assert!(done.add(7, 2).is_none());
        assert!(done.add(10, 2).is_some());
        assert!(done.add(11, 4).is_none());
        assert!(done.add(9, 2).is_none());
        assert!(done.add(u64::MAX, 1).is_none());
        assert!(done.add(8, 0).is_none());
    }

    #[test]
    fn ram_publish_bounds_gaps() {
        let mut done = Written::default();
        for k in 0..=MAX_GAPS {
            assert!(done.add((k * 2) as u64, 1).is_some());
        }
        assert!(done.add((MAX_GAPS * 2 + 2) as u64, 1).is_none());
    }

    #[tokio::test]
    async fn ram_publish_reads_physical_bytes_out_of_order_and_rejects_gaps() -> Result<()> {
        let file = tempfile::NamedTempFile::new()?;
        for fill in [true, false] {
            let mut args = CommitArgs::new(Arc::new(LocalFile::new(file.path())?));
            let stream = Stream::start(&mut args, file.path()).unwrap();
            assert!(!args.writer.requires_ordered_writes());
            args.writer.write_all_at(b"head", 0).await?;
            args.writer
                .write_all_at(b"tail", READ_SIZE as u64 + 4)
                .await?;
            if fill {
                args.writer.write_all_at(&vec![3; READ_SIZE], 4).await?;
            }
            args.writer.finalize().await?;
            drop(args);
            let result = stream.finish().await;
            if fill {
                assert_eq!(
                    result.unwrap().digest,
                    FileDigest::describe_blocking(file.path())?
                );
            } else {
                assert!(result.is_none());
            }
        }
        Ok(())
    }
}
