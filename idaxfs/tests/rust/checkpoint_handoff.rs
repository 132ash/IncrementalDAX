use anyhow::Result;
use incremental_dax::{
    catalog::LayerCatalog,
    repository::ViewRepository,
    view::{Address, ViewIndex},
};
use std::{fs, os::unix::fs::PermissionsExt};

#[test]
fn durable_candidate_retains_base_after_worker_exit_and_releases_after_publication() -> Result<()> {
    use incremental_dax::{
        prepared::{Candidate, Chunk, Identity, Run},
        publication::prepare_base,
    };
    use std::os::unix::fs::MetadataExt;
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let file = tmp.path().join("base");
    fs::write(&file, [3; 8192])?;
    fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &file)?;
    let view = ViewIndex::chunked(8192).apply(0, 8192, Address::Layer { id, offset: 0 })?;
    repo.save_view("base", &view)?;
    prepare_base(catalog.root(), "base")?;
    let base = repo.load_view("base")?;
    let upper = tmp.path().join("upper");
    fs::write(&upper, [19; 8192])?;
    let metadata = fs::metadata(&upper)?;
    let identity = Identity {
        owner: "retained".into(),
        epoch: 1,
        device: metadata.dev(),
        inode: metadata.ino(),
    };
    let record = tmp.path().join("candidate.json");
    let mut candidate = Candidate::create(
        &catalog,
        "base",
        base.view().clone(),
        identity.clone(),
        &upper,
    )?;
    candidate.advance(
        &repo,
        "base",
        0,
        1,
        vec![Chunk {
            logical: 0,
            revision: 1,
            members: 2,
            runs: vec![Run {
                first: 1,
                pages: 1,
                offset: Some(4096),
            }],
        }],
        &record,
    )?;
    drop(candidate);
    drop(base);
    repo.delete_view("base")?;
    assert!(repo.collect()?.is_empty());
    let candidate = Candidate::reopen(&catalog, &repo, &record)?;
    assert_eq!(
        candidate.view().lookup(0, 4096)?[0].address,
        Address::Layer { id, offset: 0 }
    );
    fs::set_permissions(&upper, fs::Permissions::from_mode(0o444))?;
    candidate.publish(&catalog, &repo, "snapshot", &identity, 1, 2)?;
    drop(candidate);
    repo.delete_view("snapshot")?;
    assert_eq!(repo.collect()?.len(), 2);
    assert_eq!(fs::read_dir(catalog.root().join("stores"))?.count(), 0);
    Ok(())
}

#[test]
fn preparing_one_local_root_preserves_other_local_roots() -> Result<()> {
    use incremental_dax::publication::{prepare_base, Request, Storage};
    use std::io::Write;
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let file = tmp.path().join("base");
    fs::write(&file, [3; 4096])?;
    fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &file)?;
    let mut nodes = fs::File::create(catalog.root().join("nodes.data"))?;
    let mut root = None;
    let mut position = 0;
    for depth in 0..=46 {
        let record = serde_json::json!({"left":root,"right":null,"spans":
            if depth == 0 {serde_json::json!([{"offset":0,"length":4096,"address":Address::Layer{id,offset:0}}])}
            else {serde_json::json!([])}});
        let bytes = serde_json::to_vec(&record)?;
        nodes.write_all(&(bytes.len() as u32).to_le_bytes())?;
        nodes.write_all(&bytes)?;
        root = Some(position + 1);
        position += 4 + bytes.len() as u64;
    }
    nodes.sync_all()?;
    let local = serde_json::json!({"format":3,"length":4096,"root":root,"chunk_bits":6});
    for name in ["one", "two"] {
        fs::write(
            catalog.root().join("views").join(format!("{name}.json")),
            serde_json::to_vec(&local)?,
        )?;
    }
    assert!(Storage::new(catalog.root())?
        .execute(Request::Preload { base: "one".into() })
        .is_err());
    assert_eq!(
        prepare_base(catalog.root(), "one")?["format_conversions"],
        1
    );
    assert_eq!(fs::metadata(catalog.root().join("nodes.data"))?.len(), 0);
    repo.delete_view("one")?;
    assert!(repo.collect()?.is_empty());
    let remaining = repo.load_view("two")?;
    assert_eq!(
        remaining.view().lookup(0, 4096)?[0].address,
        Address::Layer { id, offset: 0 }
    );
    assert_eq!(
        prepare_base(catalog.root(), "two")?["format_conversions"],
        1
    );
    assert_eq!(
        repo.load_view("two")?.view().lookup(0, 4096)?[0].address,
        Address::Layer { id, offset: 0 }
    );
    Ok(())
}

#[test]
fn legacy_root_retains_layers_through_collection_and_updates() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let file = tmp.path().join("base");
    fs::write(&file, [3; 8192])?;
    fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &file)?;
    let view = ViewIndex::empty(8192).apply(0, 8192, Address::Layer { id, offset: 0 })?;
    fs::write(
        catalog.root().join("views/legacy.json"),
        serde_json::to_vec(&view)?,
    )?;
    let loaded = repo.load_view("legacy")?;
    assert_eq!(loaded.view().layer_ids(), [id].into_iter().collect());
    repo.delete_view("legacy")?;
    assert!(repo.collect()?.is_empty());
    let changed = loaded.view().apply(0, 4096, Address::Zero)?;
    repo.save_view("changed", &changed)?;
    drop(loaded);
    assert!(repo.collect()?.is_empty());
    let reopened = repo.load_view("changed")?;
    assert_eq!(
        reopened.view().lookup(4096, 4096)?[0].address,
        Address::Layer { id, offset: 4096 }
    );
    drop(reopened);
    repo.delete_view("changed")?;
    assert_eq!(repo.collect()?, vec![id]);
    Ok(())
}

#[test]
fn preparation_recovers_interrupted_store_rotation() -> Result<()> {
    use incremental_dax::publication::prepare_base;
    for boundary in 0..3 {
        let tmp = tempfile::tempdir()?;
        let catalog = LayerCatalog::new(tmp.path().join("store"))?;
        let repo = ViewRepository::new(catalog.clone())?;
        let file = tmp.path().join("base.data");
        fs::write(&file, vec![71; 128 * 4096])?;
        fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
        let id = catalog.register_layer("rotation-base", &file)?;
        let view = ViewIndex::chunked(128 * 4096).apply(
            0,
            128 * 4096,
            Address::Layer { id, offset: 0 },
        )?;
        repo.save_view("base", &view)?;
        let record = fs::read(catalog.root().join("store.json"))?;
        let old: serde_json::Value = serde_json::from_slice(&record)?;
        fs::write(catalog.root().join("index-rotation.json"), &record)?;
        if boundary > 0 {
            fs::create_dir(catalog.root().join("stores"))?;
            let sealed = catalog
                .root()
                .join("stores")
                .join(format!("{}.data", old["id"].as_u64().unwrap()));
            fs::hard_link(catalog.root().join("nodes.data"), &sealed)?;
            fs::set_permissions(&sealed, fs::Permissions::from_mode(0o444))?;
            fs::remove_file(catalog.root().join("nodes.data"))?;
        }
        if boundary == 2 {
            fs::write(catalog.root().join("nodes.data"), [])?;
        }
        let prepared = prepare_base(catalog.root(), "base")?;
        assert_eq!(prepared["save_detail"]["index"]["appended_nodes"], 0);
        assert!(!catalog.root().join("index-rotation.json").exists());
        assert_eq!(fs::metadata(catalog.root().join("nodes.data"))?.len(), 0);
        let next = fs::read(catalog.root().join("store.json"))?;
        assert_ne!(next, record);
        assert_eq!(
            repo.load_view("base")?.view().lookup(0, view.len())?,
            view.lookup(0, view.len())?
        );
        prepare_base(catalog.root(), "base")?;
        assert_eq!(fs::read(catalog.root().join("store.json"))?, next);
    }
    Ok(())
}

#[test]
fn damaged_root_summary_stops_collection() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let file = tmp.path().join("base");
    fs::write(&file, [9; 4096])?;
    fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &file)?;
    repo.save_view(
        "base",
        &ViewIndex::chunked(4096).apply(0, 4096, Address::Layer { id, offset: 0 })?,
    )?;
    let path = catalog.root().join("views/base.json");
    let mut root: serde_json::Value = serde_json::from_slice(&fs::read(&path)?)?;
    root["layers"] = serde_json::json!([]);
    fs::write(path, serde_json::to_vec(&root)?)?;
    assert!(repo.load_view("base").is_err());
    assert!(repo.collect().is_err());
    assert_eq!(catalog.open_layer(id)?.read(0, 4096)?, [9; 4096]);
    Ok(())
}

#[test]
fn prepared_base_opens_in_fresh_workers_and_empty_publish_reuses_nodes() -> Result<()> {
    use incremental_dax::{
        publication::{Request, Storage},
        sources::PagePreparer,
    };
    use std::{
        io::Write,
        process::{Command, Stdio},
    };
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let file = tmp.path().join("base.data");
    let expected: Vec<_> = (0..128).flat_map(|page| vec![page as u8; 4096]).collect();
    fs::write(&file, &expected)?;
    fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("prepared-test-image", &file)?;
    let original = ViewIndex::empty(expected.len() as u64).apply(
        0,
        expected.len() as u64,
        Address::Layer { id, offset: 0 },
    )?;
    repo.save_view("base", &original)?;
    let nodes = catalog.root().join("nodes.data");
    let before = fs::metadata(&nodes)?.len();
    assert!(Storage::new(catalog.root())?
        .execute(Request::Preload {
            base: "base".into()
        })
        .is_err());
    assert_eq!(fs::metadata(&nodes)?.len(), before);
    let prepared = Command::new(env!("CARGO_BIN_EXE_idax-control"))
        .arg("--prepare-base")
        .arg(catalog.root())
        .arg("base")
        .output()?;
    assert!(
        prepared.status.success(),
        "{}",
        String::from_utf8_lossy(&prepared.stderr)
    );
    let receipt: serde_json::Value = serde_json::from_slice(&prepared.stdout)?;
    assert_eq!(receipt["format_conversions"], 1);
    let manifest = fs::read(catalog.root().join("prepared/base.json"))?;
    assert_eq!(
        fs::metadata(catalog.root().join("prepared/base.json"))?
            .permissions()
            .mode()
            & 0o222,
        0
    );
    let base_root = fs::read(catalog.root().join("views/base.json"))?;
    let prepared_nodes = fs::metadata(&nodes)?.len();
    let catalog_bytes = fs::read(catalog.root().join("catalog.json"))?;
    for worker in 0..2 {
        let upper = tmp.path().join(format!("upper-{worker}"));
        fs::write(&upper, [])?;
        fs::set_permissions(&upper, fs::Permissions::from_mode(0o444))?;
        let name = format!("empty-{worker}");
        let requests = [
            serde_json::json!({"operation":"preload","base":"base"}),
            serde_json::json!({"operation":"checkpoint","base":"base", "name":name,
                "upper":upper,"changes":[],"generation":worker+1,
                "output":tmp.path().join(format!("delta-{worker}.json")),"compact":true}),
        ];
        let mut child = Command::new(env!("CARGO_BIN_EXE_idax-control"))
            .arg("--worker")
            .arg(catalog.root())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()?;
        let mut input = child.stdin.take().unwrap();
        for request in requests {
            writeln!(input, "{request}")?;
        }
        drop(input);
        let output = child.wait_with_output()?;
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let rows: Vec<serde_json::Value> = String::from_utf8(output.stdout)?
            .lines()
            .map(serde_json::from_str)
            .collect::<std::result::Result<_, _>>()?;
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0]["ok"]["format_conversions"], 0);
        assert_eq!(rows[0]["ok"]["index_append_bytes"], 0);
        assert_eq!(rows[1]["ok"]["save_detail"]["index"]["appended_nodes"], 0);
        assert_eq!(rows[1]["ok"]["index_append_bytes"], 0);
        assert!(rows[1]["ok"]["sealed_layer"].is_null());
        let opened = repo.load_view(&name)?;
        assert!(opened.view().is_chunked());
        assert_eq!(
            opened.view().lookup(0, original.len())?,
            original.lookup(0, original.len())?
        );
        let preparer = PagePreparer::new(catalog.clone())?;
        for page in 0..128 {
            let spans = opened.view().lookup(page * 4096, 4096)?;
            let Address::Layer { id, offset } = spans[0].address else {
                panic!("missing base page");
            };
            assert_eq!(
                preparer.read(id, offset, 4096)?,
                expected[page as usize * 4096..(page as usize + 1) * 4096]
            );
        }
    }
    let mut restarted = Storage::new(catalog.root())?;
    assert_eq!(
        restarted.execute(Request::Preload {
            base: "empty-0".into()
        })?["format_conversions"],
        0
    );
    assert_eq!(fs::metadata(&nodes)?.len(), prepared_nodes);
    assert_eq!(fs::read(catalog.root().join("views/base.json"))?, base_root);
    assert_eq!(
        fs::read(catalog.root().join("prepared/base.json"))?,
        manifest
    );
    assert_eq!(
        fs::read(catalog.root().join("catalog.json"))?,
        catalog_bytes
    );
    Ok(())
}

#[test]
fn incremental_nodes_survive_reopen_and_publish_failure() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let file = tmp.path().join("base");
    fs::write(&file, vec![7; 4096 * 4096])?;
    fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &file)?;
    let repo = ViewRepository::new(catalog.clone())?;
    let view =
        ViewIndex::chunked(4096 * 4096).apply(0, 4096 * 4096, Address::Layer { id, offset: 0 })?;
    repo.save_view("base", &view)?;
    let nodes = catalog.root().join("nodes.data");
    let before = fs::metadata(&nodes)?.len();
    let changed = view.apply(13 * 4096, 4096, Address::Zero)?;
    assert!(repo.save_with_fault("base", &changed, true).is_err());
    assert!(fs::metadata(&nodes)?.len() > before);
    assert_eq!(
        repo.load_view("base")?.view().lookup(0, view.len())?,
        view.lookup(0, view.len())?
    );
    repo.save_view("child", &changed)?;
    let delta = fs::metadata(&nodes)?.len() - before;
    assert!(
        delta < 8192 && delta < before / 2,
        "delta {delta}, initial {before}"
    );
    assert!(fs::metadata(catalog.root().join("views/child.json"))?.len() < 1024);
    repo.save_view("same", &changed)?;
    assert_eq!(fs::metadata(&nodes)?.len(), before + delta);
    drop(repo);
    let repo = ViewRepository::new(catalog.clone())?;
    let loaded = repo.load_view("child")?;
    assert_eq!(
        loaded.view().lookup(0, view.len())?,
        changed.lookup(0, view.len())?
    );
    let next = loaded.view().apply(14 * 4096, 4096, Address::Zero)?;
    repo.save_view("next", &next)?;
    assert!(fs::metadata(&nodes)?.len() - before - delta < 8192);
    // An incomplete unpublished append is never traversed by a durable root.
    use std::io::Write;
    fs::OpenOptions::new()
        .append(true)
        .open(&nodes)?
        .write_all(b"orphan")?;
    assert_eq!(
        repo.load_view("next")?.view().lookup(0, view.len())?,
        next.lookup(0, view.len())?
    );
    // Existing full JSON view roots remain readable.
    fs::write(
        catalog.root().join("views/legacy.json"),
        serde_json::to_vec(&view)?,
    )?;
    assert_eq!(
        repo.load_view("legacy")?.view().lookup(0, view.len())?,
        view.lookup(0, view.len())?
    );
    println!("A12_INDEX initial_bytes={before} one_page_append_bytes={delta}");
    Ok(())
}

#[test]
fn mapped_index_rejects_truncated_and_out_of_bounds_records() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let file = tmp.path().join("base");
    fs::write(&file, [3; 4096])?;
    fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &file)?;
    let repo = ViewRepository::new(catalog.clone())?;
    let view = ViewIndex::empty(4096).apply(0, 4096, Address::Layer { id, offset: 0 })?;
    repo.save_view("base", &view)?;
    let nodes = catalog.root().join("nodes.data");
    let bytes = fs::read(&nodes)?;
    let root_path = catalog.root().join("views/base.json");
    let root: serde_json::Value = serde_json::from_slice(&fs::read(&root_path)?)?;
    for offset in [0, u64::MAX, bytes.len() as u64 + 1] {
        let mut bad = root.clone();
        bad["root"]["offset"] = offset.into();
        fs::write(
            catalog.root().join("views/bad.json"),
            serde_json::to_vec(&bad)?,
        )?;
        assert!(repo.load_view("bad").is_err());
    }
    fs::write(&nodes, &bytes[..bytes.len() - 1])?;
    assert!(repo.load_view("base").is_err());
    let mut corrupt = bytes.clone();
    let offset = root["root"]["offset"].as_u64().unwrap() as usize - 1;
    corrupt[offset..offset + 4].copy_from_slice(&u32::MAX.to_le_bytes());
    fs::write(&nodes, corrupt)?;
    assert!(repo.load_view("base").is_err());
    fs::write(&nodes, bytes)?;
    assert_eq!(
        repo.load_view("base")?.view().lookup(0, 4096)?,
        view.lookup(0, 4096)?
    );
    Ok(())
}

#[test]
fn resident_index_retry_after_short_append_does_not_reuse_unwritten_ids() -> Result<()> {
    if std::env::var_os("IDAX_INDEX_SHORT_WRITE_CHILD").is_none() {
        let status = std::process::Command::new(std::env::current_exe()?)
            .args([
                "--exact",
                "resident_index_retry_after_short_append_does_not_reuse_unwritten_ids",
                "--nocapture",
            ])
            .env("IDAX_INDEX_SHORT_WRITE_CHILD", "1")
            .status()?;
        assert!(status.success(), "short append child failed: {status}");
        return Ok(());
    }
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let file = tmp.path().join("base");
    fs::write(&file, vec![7; 4096 * 4])?;
    fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &file)?;
    let repo = ViewRepository::new(catalog.clone())?;
    let base = ViewIndex::empty(4 * 4096).apply(0, 4 * 4096, Address::Layer { id, offset: 0 })?;
    repo.save_view("base", &base)?;
    let changed = base.apply_pages(&[(0, Address::Zero), (4096, Address::Zero)])?;
    let nodes = catalog.root().join("nodes.data");
    let before = fs::metadata(&nodes)?.len();
    let mut old = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    let failed;
    unsafe {
        assert_eq!(libc::getrlimit(libc::RLIMIT_FSIZE, &mut old), 0);
        let handler = libc::signal(libc::SIGXFSZ, libc::SIG_IGN);
        let limit = libc::rlimit {
            rlim_cur: before + 17,
            rlim_max: old.rlim_max,
        };
        assert_eq!(libc::setrlimit(libc::RLIMIT_FSIZE, &limit), 0);
        failed = repo.save_view("child", &changed);
        assert_eq!(libc::setrlimit(libc::RLIMIT_FSIZE, &old), 0);
        libc::signal(libc::SIGXFSZ, handler);
    }
    assert!(failed.is_err());
    assert!(!catalog.root().join("views/child.json").exists());
    assert_eq!(
        repo.load_view("base")?.view().lookup(0, base.len())?,
        base.lookup(0, base.len())?
    );
    repo.save_view("child", &changed)?;
    assert_eq!(
        repo.load_view("child")?.view().lookup(0, base.len())?,
        changed.lookup(0, base.len())?
    );
    Ok(())
}
