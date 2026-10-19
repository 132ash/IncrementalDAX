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
