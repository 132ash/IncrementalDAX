//! One-time OCI -> native materialization. Copy only mapped logical ranges;
//! retain normal block semantics for holes and explicit zeros. No file catalog.
use super::*;
use crate::lsmt::index::Segment;
use anyhow::ensure;
use std::{fs, os::unix::fs::PermissionsExt};

impl ImageFile {
    pub async fn materialize_native_base(
        &self,
        directory: &Path,
        size: u64,
    ) -> Result<serde_json::Value> {
        ensure!(
            size >= self.size_bytes() && size % 4096 == 0,
            "native base cannot shrink or be unaligned"
        );
        ensure!(
            !directory.exists(),
            "materialization directory already exists"
        );
        let state = self.state.read().await;
        let mut mappings = Vec::new();
        let query = Segment::new(0, u32::try_from(self.size_bytes() / 512)?);
        match &state.base {
            ImageFileBase::ReadOnly(file) => {
                file.index().lookup(query, &mut mappings);
            }
            ImageFileBase::ReadWrite(_) => {
                anyhow::bail!("base materialization requires immutable input")
            }
        }
        drop(state);
        fs::create_dir_all(directory)?;
        let directory = fs::canonicalize(directory)?;
        let data = directory.join("base.data");
        let index = directory.join("base.index");
        prepare_runtime_upper(&data, Some(&index), size, UpperMode::HybridLogStructured)?;
        let global = directory.join("global.json");
        fs::write(
            &global,
            serde_json::to_vec(&serde_json::json!({"ioEngine":2,
            "enableAudit":false,"cacheConfig":{"cacheType":"file","cacheDir":directory.join("cache"),"cacheSizeGB":1},
            "download":{"enable":false}}))?,
        )?;
        let config = directory.join("image.json");
        fs::write(
            &config,
            serde_json::to_vec(&serde_json::json!({"lowers":[],
            "upper":{"mode":"hybridLogStructured","data":data,"index":index}}))?,
        )?;
        let service = ImageService::from_config_path(&global).await?;
        let target = service.create_image_file(&config).await?;
        // Merge at 4 KiB boundaries: OCI layer mappings may use 512 B sectors.
        let mut runs: Vec<(u64, u64)> = Vec::new();
        for m in mappings {
            let start = m.offset() * 512 / 4096 * 4096;
            let end = (m.end() * 512).div_ceil(4096) * 4096;
            if let Some(last) = runs.last_mut() {
                if start <= last.1 {
                    last.1 = last.1.max(end);
                    continue;
                }
            }
            runs.push((start, end));
        }
        let mut copied = 0u64;
        for (start, end) in runs {
            let mut offset = start;
            while offset < end {
                let count = (end - offset).min(4 << 20) as usize;
                let bytes = self.read_at(offset, count).await?;
                ensure!(bytes.len() == count, "short base materialization read");
                // Empty destination has no parent; omitting all-zero chunks
                // cannot resurrect data from any older generation.
                if bytes.iter().any(|b| *b != 0) {
                    ensure!(
                        target.write_at(offset, &bytes).await? == count,
                        "short materialization write"
                    );
                    copied += count as u64;
                }
                offset += count as u64;
            }
        }
        target.sync().await?;
        target.native_snapshot(&config).await?;
        let root = target
            .compile_native_index(&directory.join("root.json"))
            .await?;
        fs::set_permissions(&root.path, fs::Permissions::from_mode(0o444))?;
        fs::File::open(&root.path)?.sync_all()?;
        fs::File::open(&directory)?.sync_all()?;
        Ok(
            serde_json::json!({"root":root.path,"image_bytes":size,"copied_bytes":copied,"published_file_records":0}),
        )
    }
}
