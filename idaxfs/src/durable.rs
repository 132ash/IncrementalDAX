//! Cross-process exclusion and atomic, durable metadata publication.
use anyhow::{ensure, Result};
use serde::{de::DeserializeOwned, Serialize};
use std::fs::{self, File, OpenOptions};
use std::io::{BufReader, BufWriter, Write};
use std::os::fd::AsRawFd;
use std::path::Path;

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
    let pending = path.with_extension("pending");
    let mut file = BufWriter::with_capacity(64 * 1024, File::create(&pending)?);
    serde_json::to_writer(&mut file, value)?;
    file.flush()?;
    file.get_ref().sync_all()?;
    fs::rename(&pending, path)?;
    sync_dir(path.parent().unwrap())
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
