use incremental_dax::catalog::LayerCatalog;
use std::{
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    sync::Arc,
};

#[test]
fn identities_bounds_immutability_and_reopen() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(dir.path().join("store"))?;
    let a = dir.path().join("a");
    fs::write(&a, b"image")?;
    assert!(catalog.register_layer("image/object", &a).is_err());
    fs::set_permissions(&a, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("image/object", &a)?;
    assert_eq!(id, catalog.register_layer("image/object", &a)?);
    let b = dir.path().join("b");
    fs::write(&b, b"sealed")?;
    fs::set_permissions(&b, fs::Permissions::from_mode(0o444))?;
    let other = catalog.register_layer("checkpoint/object", &b)?;
    assert_ne!(id, other);
    let original = fs::metadata(&a)?.ino();
    fs::rename(&a, dir.path().join("moved"))?;
    let reopened = LayerCatalog::new(catalog.root())?.open_layer(id)?;
    assert_eq!(reopened.read(0, 5)?, b"image");
    assert_eq!(original, fs::metadata(&reopened.record().path)?.ino());
    assert_eq!(catalog.open_layer(other)?.read(0, 6)?, b"sealed");
    assert!(reopened.read(4, 2).is_err());
    assert!(reopened.read(u64::MAX, 1).is_err());
    assert!(reopened.read(5, 0)?.is_empty());
    Ok(())
}

#[test]
fn concurrent_registration() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let catalog = Arc::new(LayerCatalog::new(dir.path().join("store"))?);
    let path = dir.path().join("data");
    fs::write(&path, [17; 4096])?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    let tasks: Vec<_> = (0..16)
        .map(|_| {
            let catalog = catalog.clone();
            let path = path.clone();
            std::thread::spawn(move || catalog.register_layer("one-source", &path).unwrap())
        })
        .collect();
    let ids: Vec<_> = tasks.into_iter().map(|t| t.join().unwrap()).collect();
    assert!(ids.iter().all(|id| *id == ids[0]));
    Ok(())
}

#[test]
fn owned_layer_registration_pins_against_concurrent_gc() -> anyhow::Result<()> {
    use incremental_dax::repository::ViewRepository;
    use std::sync::atomic::{AtomicBool, Ordering};
    let dir = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(dir.path().join("store"))?;
    let repo = ViewRepository::new(catalog.clone())?;
    let path = dir.path().join("upper");
    fs::write(&path, [17; 4096])?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    let stop = AtomicBool::new(false);
    std::thread::scope(|scope| -> anyhow::Result<()> {
        let stop = &stop;
        let collector = scope.spawn(|| {
            while !stop.load(Ordering::Acquire) {
                repo.collect().unwrap();
                // flock does not promise fairness; leave a scheduling window
                // instead of starving registration with an artificial GC loop.
                std::thread::sleep(std::time::Duration::from_millis(1));
            }
        });
        let result = (|| -> anyhow::Result<()> {
            let mut previous = None;
            for _ in 0..64 {
                let layer = catalog.register_owned_layer(&path)?;
                assert!(previous.is_none_or(|id| layer.record().id > id));
                previous = Some(layer.record().id);
                assert_eq!(
                    catalog.open_layer(layer.record().id)?.read(0, 4096)?,
                    vec![17; 4096]
                );
            }
            Ok(())
        })();
        stop.store(true, Ordering::Release);
        collector.join().unwrap();
        result
    })
}

#[test]
fn branch_layer_namespaces_and_links_outlive_the_source_directory() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(dir.path().join("base"))?;
    let path = dir.path().join("data");
    fs::write(&path, b"base")?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o444))?;
    let base = catalog.register_layer("base", &path)?;
    let left = LayerCatalog::branch(catalog.root(), &dir.path().join("left"))?;
    let right = LayerCatalog::branch(catalog.root(), &dir.path().join("right"))?;
    for branch in [&left, &right] {
        let layer = branch.open_layer(base)?;
        assert!(layer.record().path.starts_with(branch.root()));
        assert_eq!(
            fs::metadata(&layer.record().path)?.ino(),
            fs::metadata(&path)?.ino()
        );
    }
    let left_id = left.register_owned_layer(&path)?.record().id;
    let right_id = right.register_owned_layer(&path)?.record().id;
    assert_ne!(left_id, right_id);
    assert_ne!(left_id, base);
    assert_ne!(right_id, base);
    fs::remove_dir_all(catalog.root())?;
    fs::remove_file(path)?;
    assert_eq!(left.open_layer(base)?.read(0, 4)?, b"base");
    assert_eq!(right.open_layer(base)?.read(0, 4)?, b"base");
    let child = LayerCatalog::branch(left.root(), &dir.path().join("child"))?;
    fs::remove_dir_all(left.root())?;
    let inherited = child.open_layer(left_id)?;
    assert_eq!(inherited.read(0, 4)?, b"base");
    let next = child
        .register_owned_layer(&inherited.record().path)?
        .record()
        .id;
    assert!(next > left_id && next > right_id);
    assert_eq!(child.open_layer(next)?.read(0, 4)?, b"base");
    assert_eq!(right.open_layer(right_id)?.read(0, 4)?, b"base");
    Ok(())
}

#[test]
fn concurrent_branches_reserve_distinct_layer_namespaces() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let source = LayerCatalog::new(dir.path().join("base"))?;
    let left = LayerCatalog::branch(source.root(), &dir.path().join("left"))?;
    let right = LayerCatalog::branch(source.root(), &dir.path().join("right"))?;
    let data = dir.path().join("data");
    fs::write(&data, b"page")?;
    fs::set_permissions(&data, fs::Permissions::from_mode(0o444))?;
    let ids = std::thread::scope(|scope| -> anyhow::Result<Vec<_>> {
        let handles: Vec<_> = (0..8)
            .map(|number| {
                let path = dir.path().join(format!("branch-{number}"));
                let source = if number % 2 == 0 {
                    left.root()
                } else {
                    right.root()
                };
                let data = &data;
                scope.spawn(move || -> anyhow::Result<_> {
                    let branch = LayerCatalog::branch(source, &path)?;
                    Ok(branch.register_owned_layer(data)?.record().id)
                })
            })
            .collect();
        handles.into_iter().map(|h| h.join().unwrap()).collect()
    })?;
    assert_eq!(
        ids.iter().collect::<std::collections::BTreeSet<_>>().len(),
        8
    );
    assert!(ids.iter().all(|id| id.0 & 0xffff_ffff == 1));
    Ok(())
}

#[test]
fn replaced_layer_identity_is_rejected_by_open_import_and_branch() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let catalog = LayerCatalog::new(dir.path().join("base"))?;
    let data = dir.path().join("data");
    fs::write(&data, b"base")?;
    fs::set_permissions(&data, fs::Permissions::from_mode(0o444))?;
    let id = catalog.register_layer("base", &data)?;
    let path = catalog.open_layer(id)?.record().path.clone();
    let replacement = dir.path().join("replacement");
    fs::write(&replacement, b"oops")?;
    fs::set_permissions(&replacement, fs::Permissions::from_mode(0o444))?;
    fs::rename(replacement, path)?;
    assert!(catalog.open_layer(id).is_err());
    assert!(catalog.register_layer("base", &data).is_err());
    assert!(LayerCatalog::branch(catalog.root(), &dir.path().join("child")).is_err());
    assert!(!dir.path().join("child").exists());
    Ok(())
}
