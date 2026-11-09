use incremental_dax::{
    branch::fork,
    catalog::LayerCatalog,
    instance::Instance,
    shared_pages::SharedPageStore,
    sources::PagePreparer,
    view::{Address, ViewIndex},
};
use std::{
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    sync::Arc,
};

#[test]
fn incremental_leases_share_subtrees_and_release_obsolete_layers() -> anyhow::Result<()> {
    use incremental_dax::repository::ViewRepository;
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("catalog"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let layer = |name: &str| -> anyhow::Result<_> {
        let path = tmp.path().join(name);
        fs::write(&path, vec![7; 4096])?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
        catalog.register_layer(name, &path)
    };
    let a = layer("a")?;
    let b = layer("b")?;
    // Fully populated views, with the same changed pages at two scales.
    for mib in [256u64, 1024] {
        let changes: Vec<_> = (0..mib * 256)
            .map(|p| (p * 4096, Address::Layer { id: a, offset: 0 }))
            .collect();
        let view = ViewIndex::empty(mib << 20).apply_pages(&changes)?;
        let base = repo.pin(&view)?;
        let delta: Vec<_> = (0..64)
            .map(|p| (p * 4096, Address::Layer { id: b, offset: 0 }))
            .collect();
        let next = view.apply_pages(&delta)?;
        let started = std::time::Instant::now();
        let (child, stats) = repo.pin_counted(&next)?;
        println!(
            "{}",
            serde_json::json!({"view_mib": mib, "changed_pages": 64,
            "pin_us": started.elapsed().as_secs_f64() * 1e6, "pin": stats})
        );
        assert!(
            stats.visited_nodes < 256,
            "{} visits for {mib} MiB",
            stats.visited_nodes
        );
        assert!(stats.reused_layers > 0);
        assert!(stats.opened_layers <= 1);
        drop(base);
        assert!(repo.collect()?.is_empty(), "child must own shared subtrees");
        drop(child);
    }
    // A live ViewIndex alone is not a lease; weak caches must not retain a layer.
    let view = ViewIndex::empty(4096).apply(0, 4096, Address::Layer { id: a, offset: 0 })?;
    let handle = repo.pin(&view)?;
    let empty = view.apply(0, 4096, Address::Zero)?;
    let empty_handle = repo.pin(&empty)?;
    drop(handle);
    assert_eq!(repo.collect()?, vec![a, b]);
    assert!(repo.pin(&view).is_err());
    drop(empty_handle);
    Ok(())
}

#[test]
fn repeated_checkpoint_reopen_fork_and_gc_match_bytes() -> anyhow::Result<()> {
    use incremental_dax::repository::ViewRepository;
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let store = SharedPageStore::new(Arc::new(PagePreparer::new(catalog)?));
    let dir = tmp.path().join("parent");
    let mut model = vec![0; 8 * 4096 + 73];
    let mut parent = Instance::create(&dir, ViewIndex::empty(model.len() as u64), store.clone())?;
    let mut branches = Vec::new();
    let mut random = 321u64;
    for generation in 0..32 {
        let before = parent.view().clone();
        let mut touched = [false; 9];
        // Include empty seals as well as overlapping writes/zeroes and tail I/O.
        for op in 0..(generation % 4) {
            random = random.wrapping_mul(6364136223846793005).wrapping_add(1);
            let offset = (random >> 32) as usize % model.len();
            let length = (4097 + generation).min(model.len() - offset);
            let bytes = vec![(generation * 3 + op) as u8; length];
            if op == 1 {
                parent.zero(offset as u64, length as u64)?;
                model[offset..offset + length].fill(0);
            } else {
                parent.write(offset as u64, &bytes)?;
                model[offset..offset + length].copy_from_slice(&bytes);
            }
            touched[offset / 4096..=(offset + length - 1) / 4096].fill(true);
        }
        let view = parent.seal()?;
        for (page, changed) in touched.iter().enumerate() {
            if !changed {
                let offset = page as u64 * 4096;
                let length = 4096.min(view.len() - offset);
                assert_eq!(before.lookup(offset, length)?, view.lookup(offset, length)?);
            }
        }
        assert_eq!(parent.read(0, model.len())?, model);
        drop(parent);
        repo.collect()?;
        parent = Instance::recover(&dir, store.clone())?;
        assert_eq!(parent.read(0, model.len())?, model);
        if generation % 8 == 0 {
            let mut child = fork(
                &view,
                store.clone(),
                tmp.path().join(format!("branch-{generation}")),
            )?;
            let mut expected = model.clone();
            expected[7] = 255;
            child.write(7, &[255])?;
            branches.push((child, expected));
        }
        for (child, expected) in &branches {
            assert_eq!(&child.read(0, expected.len())?, expected);
        }
        assert_eq!(parent.read(0, model.len())?, model);
    }
    Ok(())
}
#[test]
fn concurrent_branches_grandchild_and_delayed_start() -> anyhow::Result<()> {
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("store"))?;
    let path = tmp.path().join("image");
    let mut original = vec![b'A'; 4096];
    original.extend(vec![b'B'; 4096]);
    original.extend(vec![b'C'; 4096]);
    fs::write(&path, &original)?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("image", &path)?;
    let view = ViewIndex::empty(12288).apply(0, 12288, Address::Layer { id, offset: 0 })?;
    let store = SharedPageStore::new(Arc::new(PagePreparer::new(catalog)?));
    let mut parent = Instance::create(tmp.path().join("parent"), view.clone(), store.clone())?;
    parent.write(4096, b"B-prime")?;
    let snapshot = parent.seal()?;
    let object = store.acquire_view(&snapshot, 4096)?.region().clone();
    let inode = fs::metadata(&object.path)?.ino();
    let mut tasks = Vec::new();
    for index in 0..8 {
        let mut child = fork(
            &snapshot,
            store.clone(),
            tmp.path().join(format!("child-{index}")),
        )?;
        assert_eq!(fs::metadata(child.writable().path())?.len(), 0);
        assert!(child.view().shares_page_index(&snapshot, 1)?);
        let store = store.clone();
        tasks.push(std::thread::spawn(move || -> anyhow::Result<Instance> {
            let shared = store.acquire_view(child.view(), 4096)?;
            assert_eq!(fs::metadata(&shared.region().path)?.ino(), inode);
            assert_eq!(shared.region().offset, object.offset);
            child.write(8192, &[index])?;
            Ok(child)
        }));
    }
    parent.write(4096, b"parent!")?;
    let mut children: Vec<_> = tasks
        .into_iter()
        .map(|t| t.join().unwrap().unwrap())
        .collect();
    for (i, child) in children.iter().enumerate() {
        assert_eq!(child.read(8192, 1)?, [i as u8]);
        assert_eq!(child.read(4096, 7)?, b"B-prime");
    }
    let descendant = children[0].seal()?;
    let grandchild = fork(&descendant, store.clone(), tmp.path().join("grandchild"))?;
    assert_eq!(
        grandchild.view().lookup(0, 8192)?,
        snapshot.lookup(0, 8192)?
    );
    assert_eq!(
        fs::metadata(
            store
                .acquire_view(grandchild.view(), 4096)?
                .region()
                .path
                .clone()
        )?
        .ino(),
        inode
    );
    let delayed = fork(&snapshot, store, tmp.path().join("delayed"))?;
    assert_eq!(delayed.read(4096, 7)?, b"B-prime");
    assert_eq!(delayed.read(8192, 1)?, b"C");
    assert_eq!(parent.read(4096, 7)?, b"parent!");
    println!(
        "8 children + grandchild + delayed branch: static layer copies=0, shared inode unchanged"
    );
    Ok(())
}

#[test]
fn prepared_chunks_are_hidden_replayable_and_publish_without_appending() -> anyhow::Result<()> {
    use incremental_dax::{
        prepared::{Candidate, Chunk, Identity, Run},
        repository::ViewRepository,
        PAGE_SIZE,
    };
    let dir = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(dir.path().join("catalog"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let path = dir.path().join("upper");
    fs::write(&path, vec![19u8; 65 * PAGE_SIZE as usize])?;
    let meta = fs::metadata(&path)?;
    let identity = Identity {
        owner: "test".into(),
        epoch: 1,
        device: meta.dev(),
        inode: meta.ino(),
    };
    let record = dir.path().join("prepared.json");
    let mut candidate = Candidate::create(
        &catalog,
        "base",
        ViewIndex::chunked(128 * PAGE_SIZE),
        identity.clone(),
        &path,
    )?;
    let chunks = vec![Chunk {
        logical: 0,
        revision: 1,
        members: u64::MAX,
        runs: vec![Run {
            first: 0,
            pages: 64,
            offset: Some(PAGE_SIZE),
        }],
    }];
    let prepared = candidate.advance(&repo, "base", 0, 1, chunks.clone(), &record)?;
    let layer = incremental_dax::catalog::LayerId(prepared["layer"].as_u64().unwrap());
    assert!(catalog.open_layer(layer).is_err());
    assert!(candidate
        .publish(&catalog, &repo, "snapshot", &identity, 1, 2)
        .is_err());
    assert!(repo.collect()?.is_empty());
    assert_eq!(
        candidate.advance(&repo, "base", 1, 1, vec![], &record)?["prepared_nodes"],
        prepared["prepared_nodes"]
    );
    let mut moved = chunks;
    moved[0].revision = 2;
    moved[0].runs[0].offset = Some(0);
    assert!(candidate
        .advance(&repo, "base", 1, 2, moved, &record)
        .is_err());
    drop(candidate);
    let repo = ViewRepository::new(catalog.clone())?;
    let candidate = Candidate::reopen(&catalog, &repo, &record)?;
    let before = fs::metadata(catalog.root().join("nodes.data"))?.len();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    let result = candidate.publish(&catalog, &repo, "snapshot", &identity, 1, 2)?;
    assert_eq!(result["save_detail"]["index"]["appended_nodes"], 0);
    assert_eq!(result["save_detail"]["pin"]["visited_nodes"], 1);
    assert_eq!(
        before,
        fs::metadata(catalog.root().join("nodes.data"))?.len()
    );
    candidate.publish(&catalog, &repo, "snapshot", &identity, 1, 2)?;
    let restored = repo.load_view("snapshot")?;
    for p in 0..64 {
        assert_eq!(
            restored.view().lookup(p * PAGE_SIZE, PAGE_SIZE)?[0].address,
            Address::Layer {
                id: layer,
                offset: (p + 1) * PAGE_SIZE
            }
        );
    }
    assert_eq!(
        restored.view().lookup(64 * PAGE_SIZE, PAGE_SIZE)?[0].address,
        Address::Zero
    );
    Ok(())
}

#[test]
fn empty_candidate_reopens_and_publishes_without_index_growth() -> anyhow::Result<()> {
    use incremental_dax::prepared::{Candidate, Identity};
    use incremental_dax::repository::ViewRepository;
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("catalog"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let view = ViewIndex::chunked(4096);
    repo.save_view("base", &view)?;
    let path = tmp.path().join("upper");
    fs::write(&path, [0; 4096])?;
    let meta = fs::metadata(&path)?;
    let identity = Identity {
        owner: "empty".into(),
        epoch: 1,
        device: meta.dev(),
        inode: meta.ino(),
    };
    let record = tmp.path().join("prepared.json");
    let mut candidate = Candidate::create(&catalog, "base", view, identity.clone(), &path)?;
    assert_eq!(
        candidate.advance(&repo, "base", 0, 0, vec![], &record)?["prepared_nodes"],
        0
    );
    drop(candidate);
    let candidate = Candidate::reopen(&catalog, &repo, &record)?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    assert_eq!(
        candidate.publish(&catalog, &repo, "snapshot", &identity, 0, 1)?["save_detail"]["index"]
            ["appended_nodes"],
        0
    );
    assert_eq!(fs::metadata(catalog.root().join("nodes.data"))?.len(), 0);
    assert_eq!(
        repo.load_view("snapshot")?.view().lookup(0, 4096)?[0].address,
        Address::Zero
    );
    Ok(())
}

#[test]
fn chunk_partial_updates_and_cancel() -> anyhow::Result<()> {
    use incremental_dax::{
        prepared::{Candidate, Chunk, Identity, Run},
        repository::ViewRepository,
        PAGE_SIZE,
    };
    let tmp = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(tmp.path().join("catalog"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let path = tmp.path().join("upper");
    fs::write(&path, vec![0; 4 * PAGE_SIZE as usize])?;
    let meta = fs::metadata(&path)?;
    let identity = Identity {
        owner: "cancel".into(),
        epoch: 1,
        device: meta.dev(),
        inode: meta.ino(),
    };
    let record = tmp.path().join("prepared.json");
    let mut c = Candidate::create(
        &catalog,
        "base",
        ViewIndex::chunked(100 * PAGE_SIZE),
        identity,
        &path,
    )?;
    let first = Chunk {
        logical: 0,
        revision: 1,
        members: 1,
        runs: vec![Run {
            first: 0,
            pages: 1,
            offset: Some(PAGE_SIZE),
        }],
    };
    c.advance(&repo, "base", 0, 1, vec![first.clone()], &record)?;
    let mut second = first.clone();
    second.revision = 2;
    second.members |= 1 << 3;
    second.runs.push(Run {
        first: 3,
        pages: 1,
        offset: Some(PAGE_SIZE),
    });
    assert!(c
        .advance(&repo, "base", 1, 2, vec![second.clone()], &record)
        .is_err());
    second.runs[1].offset = Some(2 * PAGE_SIZE);
    c.advance(&repo, "base", 1, 2, vec![second.clone()], &record)?;
    drop(c);
    let c = Candidate::reopen(&catalog, &repo, &record)?;
    assert_eq!(c.description(&record)?["pages"], 2);
    assert_eq!(
        c.view().lookup(3 * PAGE_SIZE, PAGE_SIZE)?[0].address,
        Address::Layer {
            id: incremental_dax::catalog::LayerId(
                c.description(&record)?["layer"].as_u64().unwrap()
            ),
            offset: 2 * PAGE_SIZE
        }
    );
    let prior_root = fs::read(&record)?;
    let identity = c.identity().clone();
    drop(c);
    // A restarted consumer can bootstrap at the same revision. Simulate a crash
    // after its journal is synced but before its new root record is installed.
    let mut c = Candidate::create(
        &catalog,
        "base",
        ViewIndex::chunked(100 * PAGE_SIZE),
        identity,
        &path,
    )?;
    c.advance(&repo, "base", 0, 2, vec![second], &record)?;
    let replacement = fs::read(&record)?;
    assert_ne!(replacement, prior_root);
    drop(c);
    fs::write(&record, prior_root)?;
    let prior = Candidate::reopen(&catalog, &repo, &record)?;
    assert_eq!(prior.description(&record)?["pages"], 2);
    drop(prior);
    fs::write(&record, replacement)?;
    let c = Candidate::reopen(&catalog, &repo, &record)?;
    assert_eq!(c.description(&record)?["pages"], 2);
    c.cancel(&catalog, &record)?;
    assert!(!record.exists());
    assert_eq!(
        fs::read_dir(tmp.path())?
            .filter_map(Result::ok)
            .filter(|e| e
                .file_name()
                .to_string_lossy()
                .starts_with("prepared.json.chunks-"))
            .count(),
        0
    );
    assert_eq!(fs::read_dir(catalog.root().join("layers"))?.count(), 0);
    Ok(())
}
