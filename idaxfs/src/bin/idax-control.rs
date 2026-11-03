//! Host storage adapter, optionally resident across checkpoint generations.
//! The controller revokes all external writers before requesting publication.
use anyhow::{ensure, Context, Result};
use incremental_dax::{
    catalog::LayerCatalog,
    repository::{ViewHandle, ViewRepository},
    sources::PagePreparer,
    view::{Address, ViewIndex},
    PAGE_SIZE,
};
use serde::Deserialize;
use std::{
    fs,
    io::{self, BufRead, BufWriter, Write},
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    time::Instant,
};

#[derive(Deserialize)]
struct Change {
    logical: u64,
    offset: Option<u64>,
}
#[derive(Deserialize)]
#[serde(untagged)]
enum Changes {
    Path(PathBuf),
    Inline(Vec<Change>),
}
#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case")]
enum Request {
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
    },
}
struct CachedView {
    name: String,
    publication: Vec<u8>,
    handle: ViewHandle,
}
struct Storage {
    catalog: LayerCatalog,
    repo: ViewRepository,
    // Only the current root is retained, including its GC leases. A controller
    // restart falls back to the durable publication; this cache is not state.
    cached: Option<CachedView>,
}
impl Storage {
    fn new(directory: &Path) -> Result<Self> {
        let catalog = LayerCatalog::new(directory)?;
        let repo = ViewRepository::new(catalog.clone())?;
        Ok(Self {
            catalog,
            repo,
            cached: None,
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
        let handle = self.repo.load_view(name)?;
        ensure!(
            self.publication(name)? == publication,
            "base publication changed while loading; retry"
        );
        let view = handle.view().clone();
        self.cached = Some(CachedView {
            name: name.into(),
            publication,
            handle,
        });
        Ok(view)
    }
    fn execute(&mut self, request: Request) -> Result<serde_json::Value> {
        let started = Instant::now();
        let (base_name, next_name, upper, changes_path, generation, output) = match request {
            Request::Preload { base } => {
                let view = self.load(&base)?;
                return Ok(
                    serde_json::json!({"length": view.len(), "preload_ms": started.elapsed().as_secs_f64() * 1000.0}),
                );
            }
            Request::Checkpoint {
                base,
                name,
                upper,
                changes,
                generation,
                output,
            } => (base, name, upper, changes, generation, output),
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
        let changes = match changes_path {
            Changes::Path(path) => serde_json::from_slice(&fs::read(path)?)?,
            Changes::Inline(changes) => changes,
        };
        ensure!(
            generation > 0 && !changes.is_empty(),
            "invalid generation/empty checkpoint"
        );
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
        let layer = self.catalog.register_owned_layer(&path)?;
        let id = layer.record().id;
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
        for c in &changes {
            let (source_id, offset, source_path, source_meta) = match c.offset {
                Some(offset) => (id, offset, &layer.record().path, &meta),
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
            extents.push(
                serde_json::json!({"logical": c.logical, "length": PAGE_SIZE,
                "page": {"layer": source_id.0, "offset": offset}, "path": source_path,
                "file_offset": offset, "device": source_meta.dev(), "inode": source_meta.ino()}),
            );
        }
        let view = base.apply_pages(&pages)?;
        let apply_ms = apply_start.elapsed().as_secs_f64() * 1000.0;
        let save_start = Instant::now();
        let (handle, publication, save_detail) = self.repo.save_view_profiled(&next_name, &view)?;
        let save_ms = save_start.elapsed().as_secs_f64() * 1000.0;
        let index_bytes = fs::metadata(self.catalog.root().join("nodes.data"))?.len() - before;
        let result = serde_json::json!({"version": 1, "delta": true, "catalog": self.catalog.root(),
            "generation": generation, "length": view.len(), "extents": extents,
            "sealed_layer": id.0, "index_append_bytes": index_bytes, "body_copy_bytes": 0,
            "save_detail": save_detail, "storage_ms": {"load": load_ms, "register": register_ms, "apply": apply_ms, "save": save_ms}});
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
fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().collect();
    if args.len() == 3 && args[1] == "--worker" {
        let mut storage = Storage::new(Path::new(&args[2]))?;
        let mut output = BufWriter::with_capacity(64 * 1024, io::stdout().lock());
        for line in io::stdin().lock().lines() {
            let result = line
                .map_err(anyhow::Error::from)
                .and_then(|line| Ok(serde_json::from_str::<Request>(&line)?))
                .and_then(|request| storage.execute(request));
            let response = match result {
                Ok(mut value) => {
                    // The manifest is already durably published to output.
                    // The caller needs an acknowledgement, not a second copy
                    // of every extent through the worker's pipe.
                    if let Some(object) = value.as_object_mut() {
                        object.remove("extents");
                    }
                    serde_json::json!({"ok": value})
                }
                Err(error) => serde_json::json!({"error": format!("{error:#}")}),
            };
            serde_json::to_writer(&mut output, &response)?;
            output.write_all(b"\n")?;
            output.flush()?;
        }
        return Ok(());
    }
    ensure!(
        args.len() == 8,
        "usage: idax-control CATALOG BASE NEXT UPPER CHANGES GENERATION OUTPUT | --worker CATALOG"
    );
    Storage::new(Path::new(&args[1]))?.execute(Request::Checkpoint {
        base: args[2].clone(),
        name: args[3].clone(),
        upper: args[4].clone().into(),
        changes: Changes::Path(args[5].clone().into()),
        generation: args[6].parse()?,
        output: args[7].clone().into(),
    })?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn resident_cache_reloads_changed_roots_and_restarts_from_durable_views() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let mut storage = Storage::new(temp.path())?;
        storage
            .repo
            .save_view("base", &ViewIndex::empty(3 * PAGE_SIZE))?;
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
        };
        let first = storage.execute(request("next", "base", 2))?;
        assert_eq!(first["body_copy_bytes"], 0);
        let next = storage.load("next")?;
        assert_eq!(next.lookup(PAGE_SIZE, PAGE_SIZE)?[0].address, Address::Zero);
        // A live cache must observe same-name publication replacement.
        storage
            .repo
            .save_view("next", &ViewIndex::empty(3 * PAGE_SIZE))?;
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
