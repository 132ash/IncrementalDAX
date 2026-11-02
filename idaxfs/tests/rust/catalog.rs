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
