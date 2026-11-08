//! Cross-process exclusion and atomic, durable metadata publication.
use anyhow::{ensure, Result};
use serde::{de::DeserializeOwned, Serialize};
use std::fs::{self, File, OpenOptions};
use std::io::{BufReader, BufWriter, Write};
use std::os::fd::AsRawFd;
use std::path::Path;
use std::time::Instant;

#[derive(Default, serde::Serialize)]
pub struct WriteStats {
    pub write_calls: u64,
    pub bytes: u64,
    pub encode_write_ns: u64,
    pub file_sync_ns: u64,
    pub rename_dir_sync_ns: u64,
}
struct CountedFile {
    file: File,
    stats: WriteStats,
}
impl Write for CountedFile {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        let n = self.file.write(bytes)?;
        self.stats.write_calls += 1;
        self.stats.bytes += n as u64;
        Ok(n)
    }
    fn flush(&mut self) -> std::io::Result<()> {
        self.file.flush()
    }
}

/// Publish newline-terminated JSON. Capacity zero is the unbuffered diagnostic
/// baseline. The caller serializes writers to the same destination.
pub fn write_json_profiled<T: Serialize>(
    path: &Path,
    value: &T,
    capacity: usize,
) -> Result<WriteStats> {
    publish_json(path, value, capacity, true)
}

fn publish_json<T: Serialize>(
    path: &Path,
    value: &T,
    capacity: usize,
    newline: bool,
) -> Result<WriteStats> {
    let pending = path.with_extension("pending");
    let start = Instant::now();
    let mut writer = BufWriter::with_capacity(
        capacity,
        CountedFile {
            file: File::create(&pending)?,
            stats: WriteStats::default(),
        },
    );
    serde_json::to_writer(&mut writer, value)?;
    if newline {
        writer.write_all(b"\n")?;
    }
    writer.flush()?;
    writer.get_mut().stats.encode_write_ns = start.elapsed().as_nanos() as u64;
    let start = Instant::now();
    writer.get_ref().file.sync_all()?;
    writer.get_mut().stats.file_sync_ns = start.elapsed().as_nanos() as u64;
    let start = Instant::now();
    fs::rename(pending, path)?;
    sync_dir(path.parent().unwrap())?;
    writer.get_mut().stats.rename_dir_sync_ns = start.elapsed().as_nanos() as u64;
    Ok(writer.into_inner().map_err(|e| e.into_error())?.stats)
}

pub(crate) struct Lock(File);
impl Lock {
    pub fn try_exclusive(path: &Path) -> Result<Option<Self>> {
        match Self::acquire(path, libc::LOCK_EX | libc::LOCK_NB) {
            Ok(lock) => Ok(Some(lock)),
            Err(e)
                if e.downcast_ref::<std::io::Error>()
                    .is_some_and(|e| e.kind() == std::io::ErrorKind::WouldBlock) =>
            {
                Ok(None)
            }
            Err(e) => Err(e),
        }
    }
    pub fn exclusive(path: &Path) -> Result<Self> {
        Self::acquire(path, libc::LOCK_EX)
    }
    pub fn shared(path: &Path) -> Result<Self> {
        Self::acquire(path, libc::LOCK_SH)
    }
    fn acquire(path: &Path, operation: i32) -> Result<Self> {
        let file = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(path)?;
        loop {
            // SAFETY: live descriptor, flock does not retain a userspace pointer.
            if unsafe { libc::flock(file.as_raw_fd(), operation) } == 0 {
                break;
            }
            let e = std::io::Error::last_os_error();
            if e.kind() != std::io::ErrorKind::Interrupted {
                return Err(e.into());
            }
        }
        Ok(Self(file))
    }
}
impl Drop for Lock {
    fn drop(&mut self) {
        // Closing also releases the lock, including on process death.
        unsafe {
            libc::flock(self.0.as_raw_fd(), libc::LOCK_UN);
        }
    }
}
pub(crate) fn read_json<T: DeserializeOwned>(path: &Path) -> Result<T> {
    Ok(serde_json::from_reader(BufReader::new(File::open(path)?))?)
}
/// Caller holds the lock covering `path`. A leftover .pending is never read.
pub(crate) fn write_json<T: Serialize>(path: &Path, value: &T) -> Result<()> {
    publish_json(path, value, 64 * 1024, false).map(|_| ())
}
pub(crate) fn sync_dir(path: &Path) -> Result<()> {
    Ok(File::open(path)?.sync_all()?)
}
pub(crate) fn range(size: u64, offset: u64, length: u64) -> Result<()> {
    ensure!(
        offset <= size && length <= size - offset,
        "range exceeds object length"
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn failed_serialization_preserves_published_metadata() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let path = directory.path().join("task.json");
        write_json_profiled(&path, &"previous", 65536)?;
        let invalid = std::collections::BTreeMap::from([(vec![1, 2], 3)]);
        assert!(write_json_profiled(&path, &invalid, 65536).is_err());
        assert_eq!(read_json::<String>(&path)?, "previous");
        write_json_profiled(&path, &"retry", 65536)?;
        assert_eq!(read_json::<String>(&path)?, "retry");
        Ok(())
    }

    #[test]
    fn metadata_publication_streams_beyond_sixteen_mib() -> Result<()> {
        let directory = tempfile::tempdir()?;
        let path = directory.path().join("metadata.json");
        let value = "x".repeat(17 * 1024 * 1024);
        write_json(&path, &value)?;
        assert!(fs::metadata(&path)?.len() > 16 * 1024 * 1024);
        assert_eq!(read_json::<String>(&path)?, value);
        write_json(&path, &"replacement")?;
        assert_eq!(read_json::<String>(&path)?, "replacement");
        Ok(())
    }
}
