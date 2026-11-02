use anyhow::Result;
use incremental_dax::{
    catalog::LayerCatalog,
    repository::ViewRepository,
    view::{Address, ViewIndex},
};
use std::{fs, os::unix::fs::PermissionsExt};

#[test]
fn incremental_nodes_survive_reopen_and_publish_failure() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let file = tmp.path().join("base");
    fs::write(&file, vec![7; 4096 * 128])?;
    fs::set_permissions(&file, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &file)?;
    let repo = ViewRepository::new(catalog.clone())?;
    let view =
        ViewIndex::empty(4096 * 128).apply(0, 4096 * 128, Address::Layer { id, offset: 0 })?;
    repo.save_view("base", &view)?;
    let nodes = catalog.root().join("nodes.data");
    let before = fs::metadata(&nodes)?.len();
    let changed = view.apply(13 * 4096, 4096, Address::Zero)?;
    assert!(repo.save_with_fault("base", &changed, true).is_err());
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
    assert!(fs::metadata(catalog.root().join("views/child.json"))?.len() < 128);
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
        bad["root"] = offset.into();
        fs::write(
            catalog.root().join("views/bad.json"),
            serde_json::to_vec(&bad)?,
        )?;
        assert!(repo.load_view("bad").is_err());
    }
    fs::write(&nodes, &bytes[..bytes.len() - 1])?;
    assert!(repo.load_view("base").is_err());
    let mut corrupt = bytes.clone();
    let offset = root["root"].as_u64().unwrap() as usize - 1;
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
