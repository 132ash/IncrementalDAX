//! The branch is the owning image, never a caller-provided filename.
use super::*;
use crate::backend::local::LateCount;
use anyhow::ensure;
use std::os::unix::fs::MetadataExt;

impl ImageFile {
    pub async fn late_reserve(&self) -> Result<(PathBuf, u64, u64, u64, [Arc<LateCount>; 2])> {
        let state = self.state.read().await;
        let current = state.base.writable().context("private upper required")?;
        let (dev, ino) = current.late_identity().await?;
        let path = std::fs::canonicalize(&state.config.upper.data)?;
        let st = path.metadata()?;
        ensure!((st.dev(), st.ino()) == (dev, ino), "upper pathname changed");
        let offset = current.late_reserve().await?;
        Ok((path, dev, ino, offset, current.late_counters(offset)?))
    }

    pub async fn late_finish(
        &self,
        dev: u64,
        ino: u64,
        offset: u64,
        logical: Option<u64>,
    ) -> Result<()> {
        let state = self.state.read().await;
        let current = state.base.writable().context("private upper required")?;
        ensure!(
            current.late_identity().await? == (dev, ino),
            "upper generation changed"
        );
        current.late_finish(offset, logical).await
    }
}
