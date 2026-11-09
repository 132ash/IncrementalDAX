//! Host storage adapter, optionally resident across checkpoint generations.
//! The controller revokes all external writers before requesting publication.
use crate::{
    catalog::LayerCatalog,
    prepared::{Candidate, Chunk, Identity},
    repository::{ViewHandle, ViewRepository},
    sources::PagePreparer,
    view::{Address, ViewIndex},
    PAGE_SIZE,
};
use anyhow::{ensure, Context, Result};
use serde::Deserialize;
use std::{
    fs,
    io::Write,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    time::Instant,
};

/// Convert an imported root once, before starting its runtime publisher.
pub fn prepare_base(directory: &Path, name: &str) -> Result<serde_json::Value> {
    let started = Instant::now();
    let catalog = LayerCatalog::new(directory)?;
    let _transaction = crate::durable::Lock::shared(&catalog.root().join("lifecycle.lock"))?;
    let _lock = crate::durable::Lock::exclusive(&catalog.root().join("prepare.lock"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let original = repo.load_view(name)?;
    let conversions = u64::from(!original.view().is_prepared());
    let view = original.view().to_chunked()?;
    let (_, root_bytes, stats) = repo.save_view_profiled(name, &view)?;
    let stored: crate::index_store::StoredView = serde_json::from_slice(&root_bytes)?;
    let sealed = crate::index_store::seal_prepared(catalog.root(), &stored)?;
    let root: serde_json::Value = serde_json::from_slice(&root_bytes)?;
    let primary = root["root"]["store_id"].as_u64();
    let node_path = sealed
        .iter()
        .find(|(record, _)| Some(record.id) == primary)
        .or_else(|| sealed.first())
        .map(|(_, path)| path.clone())
        .unwrap_or_else(|| catalog.root().join("nodes.data"));
    let nodes = fs::metadata(&node_path)?;
    let layers = view
        .layer_ids()
        .into_iter()
        .map(|id| Ok(catalog.open_layer(id)?.record().clone()))
        .collect::<Result<Vec<_>>>()?;
    let manifest = serde_json::json!({
        "version": 1, "build_version": env!("CARGO_PKG_VERSION"),
        "base": name, "length": view.len(), "chunk_pages": 64,
        "index_format": 4, "root": root,
        "stores": sealed.iter().map(|(record,path)|serde_json::json!({"id":record.id,"path":path,"device":record.device,"inode":record.inode})).collect::<Vec<_>>(),
        "store": {"id":primary, "path": node_path, "device": nodes.dev(), "inode": nodes.ino(),
                  "prepared_bytes": nodes.len()},
        "layers": layers,
    });
    let prepared = catalog.root().join("prepared");
    fs::create_dir_all(&prepared)?;
    let path = prepared.join(format!("{name}.json"));
    crate::durable::write_json(&path, &manifest)?;
    for file in [
        &path,
        &catalog.root().join("views").join(format!("{name}.json")),
    ] {
        fs::set_permissions(file, fs::Permissions::from_mode(0o444))?;
        fs::File::open(file)?.sync_all()?;
    }
    crate::durable::sync_dir(&prepared)?;
    crate::durable::sync_dir(catalog.root())?;
    Ok(
        serde_json::json!({"phase": "image_prepare", "manifest": path,
        "image_prepare_ms": started.elapsed().as_secs_f64() * 1000.0,
        "format_conversions": conversions, "save_detail": stats,
        "base": name, "root": root, "index_format": 4, "chunk_pages": 64}),
    )
}

/// Start an empty writer whose immutable objects are shared with a named root.
pub fn branch_base(source: &Path, name: &str, destination: &Path) -> Result<serde_json::Value> {
    let started = Instant::now();
    let source_catalog = LayerCatalog::new(source)?;
    let _transaction = crate::durable::Lock::shared(&source_catalog.root().join("lifecycle.lock"))?;
    let _views = crate::durable::Lock::shared(&source_catalog.root().join("views.lock"))?;
    let repo = ViewRepository::new(source_catalog.clone())?;
    let handle = repo.load_view(name)?;
    ensure!(
        handle.view().is_prepared(),
        "branch source needs preparation"
    );
    let root: crate::index_store::StoredView = serde_json::from_slice(&fs::read(
        source_catalog
            .root()
            .join("views")
            .join(format!("{name}.json")),
    )?)?;
    crate::index_store::seal_prepared(source_catalog.root(), &root)?;
    let catalog = LayerCatalog::branch(source_catalog.root(), destination)?;
    crate::index_store::copy_root_stores(source_catalog.root(), catalog.root(), &root)?;
    let destination_repo = ViewRepository::new(catalog.clone())?;
    let (_, _, stats) = destination_repo.save_view_profiled(name, handle.view())?;
    ensure!(
        stats.index.appended_bytes == 0,
        "branch creation copied index nodes"
    );
    let prepared = prepare_base(catalog.root(), name)?;
    Ok(
        serde_json::json!({"phase":"instance_start", "catalog":catalog.root(),
        "base":name,"base_index_copy_bytes":0,"index_append_bytes":0,
        "manifest":prepared["manifest"],"instance_start_ms":started.elapsed().as_secs_f64()*1000.0}),
    )
}

#[derive(Deserialize)]
#[serde(from = "ChangeRecord")]
pub struct Change {
    pub logical: u64,
    pub offset: Option<u64>,
}
#[derive(Deserialize)]
#[serde(untagged)]
enum ChangeRecord {
    Pair((u64, Option<u64>)),
    Object { logical: u64, offset: Option<u64> },
}
impl From<ChangeRecord> for Change {
    fn from(record: ChangeRecord) -> Self {
        let (logical, offset) = match record {
            ChangeRecord::Pair(pair) => pair,
            ChangeRecord::Object { logical, offset } => (logical, offset),
        };
        Self { logical, offset }
    }
}
#[derive(Deserialize)]
#[serde(untagged)]
pub enum Changes {
    Path(PathBuf),
    Inline(Vec<Change>),
    Binary { binary: PathBuf, count: usize },
}
#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case")]
pub enum Request {
    Stage {
        base: String,
        upper: PathBuf,
        identity: Identity,
        from_revision: u64,
        revision: u64,
        chunks: Vec<Chunk>,
        record: PathBuf,
    },
    PublishPrepared {
        #[serde(default)]
        descriptor: bool,
        record: PathBuf,
        name: String,
        identity: Identity,
        revision: u64,
        generation: u64,
        output: PathBuf,
    },
    ExportPrepared {
        record: PathBuf,
        generation: u64,
    },
    CancelPrepared {
        record: PathBuf,
    },
    Preload {
        base: String,
    },
    Checkpoint {
        base: String,
        name: String,
        upper: PathBuf,
        changes: Changes,
        generation: u64,
        output: PathBuf,
        #[serde(default)]
        compact: bool,
    },
}
struct CachedView {
    name: String,
    publication: Vec<u8>,
    handle: ViewHandle,
}
pub struct Storage {
    catalog: LayerCatalog,
    repo: ViewRepository,
    // Only the current root is retained, including its GC leases. A controller
    // restart falls back to the durable publication; this cache is not state.
    cached: Option<CachedView>,
    candidate: Option<(PathBuf, Candidate)>,
    loads: u64,
    initialization: serde_json::Value,
}
impl Storage {
    pub fn new(directory: &Path) -> Result<Self> {
        let catalog = LayerCatalog::new(directory)?;
        let repo = ViewRepository::new(catalog.clone())?;
        Ok(Self {
            catalog,
            repo,
            cached: None,
            candidate: None,
            loads: 0,
            initialization: serde_json::Value::Null,
        })
    }
    fn publication(&self, name: &str) -> Result<Vec<u8>> {
        ensure!(
            !name.is_empty()
                && name
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_'),
            "invalid view name"
        );
        Ok(fs::read(
            self.catalog
                .root()
                .join("views")
                .join(format!("{name}.json")),
        )?)
    }
    fn load(&mut self, name: &str) -> Result<ViewIndex> {
        let publication = self.publication(name)?;
        if let Some(cached) = &self.cached {
            if cached.name == name && cached.publication == publication {
                return Ok(cached.handle.view().clone());
            }
        }
        // Detect replacement while loading, rather than associating a stale
        // tree with the bytes of a newer publication.
        let start = Instant::now();
        let handle = self.repo.load_view(name)?;
        let load_ms = start.elapsed().as_secs_f64() * 1000.0;
        self.loads += 1;
        ensure!(
            self.publication(name)? == publication,
            "base publication changed while loading; retry"
        );
        ensure!(
            handle.view().is_prepared(),
            "base needs preparation: idax-control --prepare-base CATALOG BASE"
        );
        let view = handle.view().clone();
        self.initialization = serde_json::json!({"phase":"instance_start", "load_ms":load_ms,
            "convert_ms":0, "format_conversions":0, "index_append_bytes":0});
        self.cached = Some(CachedView {
            name: name.into(),
            publication,
            handle,
        });
        Ok(view)
    }
    pub fn execute(&mut self, request: Request) -> Result<serde_json::Value> {
        let request_start = Instant::now();
        let request = match request {
            Request::Stage {
                base,
                upper,
                identity,
                from_revision,
                revision,
                chunks,
                record,
            } => {
                if self.candidate.as_ref().is_none_or(|(p, c)| {
                    p != &record || c.identity() != &identity || from_revision == 0
                }) {
                    let candidate = if record.exists() && from_revision != 0 {
                        Candidate::reopen(&self.catalog, &self.repo, &record)?
                    } else {
                        let view = self.load(&base)?;
                        Candidate::create(&self.catalog, &base, view, identity.clone(), &upper)?
                    };
                    self.candidate = Some((record.clone(), candidate));
                    self.cached = None;
                }
                let c = &mut self.candidate.as_mut().unwrap().1;
                let mut result =
                    c.advance(&self.repo, &base, from_revision, revision, chunks, &record)?;
                result["prepare_ms"] = (request_start.elapsed().as_secs_f64() * 1000.0).into();
                return Ok(result);
            }
            Request::PublishPrepared {
                descriptor,
                record,
                name,
                identity,
                revision,
                generation,
                output,
            } => {
                if self.candidate.as_ref().is_none_or(|(p, _)| p != &record) {
                    self.candidate = Some((
                        record.clone(),
                        Candidate::reopen(&self.catalog, &self.repo, &record)?,
                    ));
                }
                let mut result = self.candidate.as_ref().unwrap().1.publish(
                    &self.catalog,
                    &self.repo,
                    &name,
                    &identity,
                    revision,
                    generation,
                )?;
                if !descriptor {
                    let manifest = self
                        .candidate
                        .as_ref()
                        .unwrap()
                        .1
                        .manifest(&self.catalog, generation)?;
                    result["version"] = 2.into();
                    result["extents"] = manifest["extents"].clone();
                }
                let handle = self.repo.pin(self.candidate.as_ref().unwrap().1.view())?;
                self.cached = Some(CachedView {
                    name: name.clone(),
                    publication: self.publication(&name)?,
                    handle,
                });
                let pending = output.with_extension("pending");
                let mut file = fs::File::create(&pending)?;
                file.write_all(&serde_json::to_vec(&result)?)?;
                file.sync_all()?;
                fs::rename(pending, &output)?;
                fs::File::open(output.parent().context("output needs a parent")?)?.sync_all()?;
                return Ok(result);
            }
            Request::ExportPrepared { record, generation } => {
                if self.candidate.as_ref().is_none_or(|(p, _)| p != &record) {
                    self.candidate = Some((
                        record.clone(),
                        Candidate::reopen(&self.catalog, &self.repo, &record)?,
                    ));
                }
                return Ok(
                    serde_json::json!({"manifest": self.candidate.as_ref().unwrap().1.manifest(&self.catalog, generation)?}),
                );
            }
            Request::CancelPrepared { record } => {
                if self.candidate.as_ref().is_none_or(|(p, _)| p != &record) {
                    self.candidate = Some((
                        record.clone(),
                        Candidate::reopen(&self.catalog, &self.repo, &record)?,
                    ));
                }
                self.candidate
                    .take()
                    .unwrap()
                    .1
                    .cancel(&self.catalog, &record)?;
                return Ok(serde_json::json!({"cancelled":true}));
            }
            other => other,
        };
        let started = Instant::now();
        let (base_name, next_name, upper, changes_path, generation, output, compact) = match request
        {
            Request::Preload { base } => {
                let before = self.loads;
                let view = self.load(&base)?;
                return Ok(
                    serde_json::json!({"length": view.len(), "preload_ms": started.elapsed().as_secs_f64() * 1000.0,
                        "base_loads":self.loads-before,"format_conversions":0,
                        "index_append_bytes":0,"loaded_nodes":view.loaded_node_count(),"initialization":self.initialization}),
                );
            }
            Request::Checkpoint {
                base,
                name,
                upper,
                changes,
                generation,
                output,
                compact,
            } => (base, name, upper, changes, generation, output, compact),
            _ => unreachable!(),
        };
        let base = self.load(&base_name)?;
        let load_ms = started.elapsed().as_secs_f64() * 1000.0;
        let register_start = Instant::now();
        let path = fs::canonicalize(upper)?;
        let meta = fs::metadata(&path)?;
        ensure!(
            meta.mode() & 0o222 == 0,
            "writer must be revoked before seal"
        );
        let changes_path = match changes_path {
            Changes::Path(path) => serde_json::from_slice::<Changes>(&fs::read(path)?)?,
            changes => changes,
        };
        let changes = match changes_path {
            Changes::Path(_) => anyhow::bail!("nested change paths"),
            Changes::Inline(changes) => changes,
            Changes::Binary { binary, count } => {
                let bytes = fs::read(binary)?;
                ensure!(
                    count <= (base.len() / PAGE_SIZE) as usize
                        && count.checked_mul(16) == Some(bytes.len()),
                    "invalid binary change length"
                );
                bytes
                    .chunks_exact(16)
                    .map(|row| {
                        let logical = u64::from_le_bytes(row[..8].try_into().unwrap());
                        let offset = u64::from_le_bytes(row[8..].try_into().unwrap());
                        Change {
                            logical,
                            offset: (offset != u64::MAX).then_some(offset),
                        }
                    })
                    .collect()
            }
        };
        ensure!(generation > 0, "invalid generation");
        let mut previous = None;
        let mut slots = std::collections::BTreeSet::new();
        for c in &changes {
            ensure!(
                c.logical % PAGE_SIZE == 0
                    && c.logical
                        .checked_add(PAGE_SIZE)
                        .is_some_and(|end| end <= base.len())
                    && c.offset.is_none_or(|offset| offset % PAGE_SIZE == 0
                        && offset
                            .checked_add(PAGE_SIZE)
                            .is_some_and(|end| end <= meta.len())
                        && slots.insert(offset))
                    && previous.is_none_or(|p| p < c.logical),
                "invalid private page index"
            );
            previous = Some(c.logical);
        }
        let layer = if changes.is_empty() {
            None
        } else {
            Some(self.catalog.register_owned_layer(&path)?)
        };
        let id = layer.as_ref().map(|layer| layer.record().id);
        let register_ms = register_start.elapsed().as_secs_f64() * 1000.0;
        let apply_start = Instant::now();
        let before = fs::metadata(self.catalog.root().join("nodes.data"))
            .map(|m| m.len())
            .unwrap_or(0);
        let zero = if changes.iter().any(|c| c.offset.is_none()) {
            Some(
                PagePreparer::new(self.catalog.clone())?
                    .prepare_view_page(&ViewIndex::empty(PAGE_SIZE), 0)?,
            )
        } else {
            None
        };
        let zero_meta = zero.as_ref().map(|z| fs::metadata(&z.path)).transpose()?;
        let mut pages = Vec::with_capacity(changes.len());
        let mut extents = Vec::with_capacity(changes.len());
        let mut records: Vec<[u64; 4]> = Vec::with_capacity(changes.len());
        let mut sources = layer.as_ref().map_or_else(Vec::new, |layer| {
            vec![serde_json::json!({"layer": layer.record().id.0,
                "path": layer.record().path, "device": meta.dev(), "inode": meta.ino()})]
        });
        if let (Some(z), Some(m)) = (&zero, &zero_meta) {
            sources.push(serde_json::json!({"layer": z.page.layer.0,
                "path": z.path, "device": m.dev(), "inode": m.ino()}));
        }
        for c in &changes {
            let (source_id, offset, source_path, source_meta) = match c.offset {
                Some(offset) => (
                    id.unwrap(),
                    offset,
                    &layer.as_ref().unwrap().record().path,
                    &meta,
                ),
                None => {
                    let z = zero.as_ref().unwrap();
                    (z.page.layer, z.offset, &z.path, zero_meta.as_ref().unwrap())
                }
            };
            pages.push((
                c.logical,
                Address::Layer {
                    id: source_id,
                    offset,
                },
            ));
            if compact {
                let source = u64::from(c.offset.is_none());
                if let Some(last) = records.last_mut().filter(|last| {
                    last[0] + last[1] == c.logical
                        && last[2] == source
                        && last[3] + last[1] == offset
                }) {
                    last[1] += PAGE_SIZE;
                } else {
                    records.push([c.logical, PAGE_SIZE, source, offset]);
                }
            } else {
                extents.push(
                    serde_json::json!({"logical": c.logical, "length": PAGE_SIZE,
                "page": {"layer": source_id.0, "offset": offset}, "path": source_path,
                "file_offset": offset, "device": source_meta.dev(), "inode": source_meta.ino()}),
                );
            }
        }
        let view = base.apply_pages(&pages)?;
        let apply_ms = apply_start.elapsed().as_secs_f64() * 1000.0;
        let save_start = Instant::now();
        let (handle, publication, save_detail) = self.repo.save_view_profiled(&next_name, &view)?;
        let save_ms = save_start.elapsed().as_secs_f64() * 1000.0;
        let index_bytes = fs::metadata(self.catalog.root().join("nodes.data"))?.len() - before;
        let mut result = serde_json::json!({"version": 1, "delta": true, "catalog": self.catalog.root(),
            "generation": generation, "length": view.len(), "extents": extents,
            "sealed_layer": id.map(|id| id.0), "index_append_bytes": index_bytes, "body_copy_bytes": 0,
            "save_detail": save_detail, "storage_ms": {"load": load_ms, "register": register_ms, "apply": apply_ms, "save": save_ms}});
        if compact {
            result["version"] = 2.into();
            result["sources"] = serde_json::to_value(sources)?;
            result["extents"] = serde_json::to_value(records)?;
        }
        let pending = output.with_extension("pending");
        let mut file = fs::File::create(&pending)?;
        file.write_all(&serde_json::to_vec(&result)?)?;
        file.sync_all()?;
        fs::rename(pending, &output)?;
        fs::File::open(output.parent().context("output needs a parent directory")?)?.sync_all()?;
        self.cached = Some(CachedView {
            name: next_name,
            publication,
            handle,
        });
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn compact_delta_deduplicates_sources_and_merges_only_contiguous_offsets() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let mut storage = Storage::new(temp.path())?;
        storage
            .repo
            .save_view("base", &ViewIndex::chunked(4 * PAGE_SIZE))?;
        let upper = temp.path().join("upper");
        fs::write(&upper, vec![7; 3 * PAGE_SIZE as usize])?;
        fs::set_permissions(&upper, fs::Permissions::from_mode(0o444))?;
        let request = serde_json::from_value(serde_json::json!({
            "operation": "checkpoint", "base": "base", "name": "next", "upper": upper,
            "generation": 2, "output": temp.path().join("delta.json"), "compact": true,
            "changes": [[0, 0], [4096, 4096], [8192, null], [12288, null]]
        }))?;
        let delta = storage.execute(request)?;
        assert_eq!(delta["version"], 2);
        assert_eq!(delta["sources"].as_array().unwrap().len(), 2);
        let rows = delta["extents"].as_array().unwrap();
        assert_eq!(rows.len(), 3);
        assert_eq!(rows[0], serde_json::json!([0, 8192, 0, 0]));
        assert_eq!(rows[1][2], 1);
        assert_eq!(rows[2][2], 1);
        assert_eq!(rows[1][3], rows[2][3]);
        let view = storage.load("next")?;
        assert!(matches!(
            view.lookup(PAGE_SIZE, PAGE_SIZE)?[0].address,
            Address::Layer {
                offset: PAGE_SIZE,
                ..
            }
        ));
        let binary = temp.path().join("changes.bin");
        let bytes: Vec<_> = [0u64, 0, 4096, 4096, 8192, u64::MAX, 12288, u64::MAX]
            .into_iter()
            .flat_map(u64::to_le_bytes)
            .collect();
        fs::write(&binary, &bytes)?;
        let request = |name: &str| {
            serde_json::from_value(serde_json::json!({
                "operation": "checkpoint", "base": "next", "name": name,
                "upper": temp.path().join("upper"), "generation": 3,
                "output": temp.path().join(format!("{name}.json")), "compact": true,
                "changes": {"binary": binary, "count": 4}
            }))
        };
        let from_binary = storage.execute(request("binary-next")?)?;
        assert_eq!(from_binary["extents"], delta["extents"]);
        fs::write(&binary, &bytes[..bytes.len() - 1])?;
        assert!(storage.execute(request("truncated")?).is_err());
        assert!(!temp.path().join("views/truncated.json").exists());
        Ok(())
    }

    #[test]
    fn resident_cache_reloads_changed_roots_and_restarts_from_durable_views() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let mut storage = Storage::new(temp.path())?;
        storage
            .repo
            .save_view("base", &ViewIndex::chunked(3 * PAGE_SIZE))?;
        storage.execute(Request::Preload {
            base: "base".into(),
        })?;
        let upper = temp.path().join("upper");
        fs::write(
            &upper,
            [vec![7; PAGE_SIZE as usize], vec![9; PAGE_SIZE as usize]].concat(),
        )?;
        fs::set_permissions(&upper, fs::Permissions::from_mode(0o444))?;
        let changes = temp.path().join("changes.json");
        fs::write(
            &changes,
            br#"[{"logical":0,"offset":0},{"logical":8192,"offset":4096}]"#,
        )?;
        let request = |name: &str, base: &str, generation| Request::Checkpoint {
            base: base.into(),
            name: name.into(),
            upper: upper.clone(),
            changes: Changes::Path(changes.clone()),
            generation,
            output: temp.path().join(format!("{name}-manifest.json")),
            compact: false,
        };
        let first = storage.execute(request("next", "base", 2))?;
        assert_eq!(first["body_copy_bytes"], 0);
        let next = storage.load("next")?;
        assert_eq!(next.lookup(PAGE_SIZE, PAGE_SIZE)?[0].address, Address::Zero);
        // A live cache must observe same-name publication replacement.
        storage
            .repo
            .save_view("next", &ViewIndex::chunked(3 * PAGE_SIZE))?;
        assert_eq!(
            storage.load("next")?.lookup(0, PAGE_SIZE)?[0].address,
            Address::Zero
        );
        // An invalid operation leaves the worker usable and publishes no root.
        fs::write(&changes, br#"[{"logical":1,"offset":0}]"#)?;
        assert!(storage.execute(request("bad", "next", 3)).is_err());
        assert!(!temp.path().join("views/bad.json").exists());
        fs::write(&changes, br#"[{"logical":4096,"offset":null}]"#)?;
        storage.execute(request("final", "next", 3))?;
        let expected = storage.load("final")?.lookup(0, 3 * PAGE_SIZE)?;
        drop(storage);
        let mut reopened = Storage::new(temp.path())?;
        assert_eq!(reopened.load("final")?.lookup(0, 3 * PAGE_SIZE)?, expected);
        // A fresh process can extend the durable root without cached state.
        reopened.execute(request("recovered", "final", 4))?;
        assert_eq!(reopened.load("recovered")?.len(), 3 * PAGE_SIZE);
        // Inline deltas use the same validation/publication path as legacy
        // files; their authoritative copy is the controller's durable intent.
        let inline: Request = serde_json::from_value(serde_json::json!({
            "operation": "checkpoint", "base": "recovered", "name": "inline",
            "upper": upper, "changes": [{"logical": 0, "offset": 4096}],
            "generation": 5, "output": temp.path().join("inline-manifest.json")
        }))?;
        reopened.execute(inline)?;
        assert!(matches!(
            reopened.load("inline")?.lookup(0, PAGE_SIZE)?[0].address,
            Address::Layer { offset: 4096, .. }
        ));
        Ok(())
    }
}
