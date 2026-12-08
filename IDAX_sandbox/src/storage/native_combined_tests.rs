use super::*;

#[test]
fn combined_initializer_persists_direct_io_and_refuses_existing_upper() -> Result<()> {
    let dir = tempfile::tempdir()?;
    initialize_mode_engine(dir.path(), 4096, &[], UpperMode::HybridLogStructured, 2)?;
    let global: Value = serde_json::from_slice(&fs::read(dir.path().join("global.json"))?)?;
    assert_eq!(global["ioEngine"], 2);
    let before = fs::read(dir.path().join("upper.index"))?;
    assert!(
        initialize_mode_engine(dir.path(), 4096, &[], UpperMode::HybridLogStructured, 2).is_err()
    );
    assert_eq!(fs::read(dir.path().join("upper.index"))?, before);
    Ok(())
}
