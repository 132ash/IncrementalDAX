//! Static-DAX snapshots copy private upper files; they never seal the live upper.
use anyhow::{ensure, Context, Result};
use serde_json::{json, Value};
use std::{fs::{self, File, OpenOptions}, io, os::unix::fs::{MetadataExt, PermissionsExt}, path::Path};
use std::time::Instant;

fn evidence(source: &fs::Metadata, target: &fs::Metadata, bytes: u64) -> Result<Value> {
    ensure!(source.len() == bytes && target.len() == bytes, "private upper short copy");
    ensure!((source.dev(), source.ino()) != (target.dev(), target.ino()),
            "private upper must have an independent inode");
    Ok(json!({"bytes":bytes, "from":[source.dev(), source.ino()], "to":[target.dev(), target.ino()]}))
}

#[cfg(test)]
pub(crate) fn copy_upper(upper: &Value, directory: &Path) -> Result<Value> {
    Ok(copy_upper_measured(upper, directory)?.0)
}

/// Include both files, permission changes and durability barriers in the copy time.
pub(crate) fn copy_upper_measured(upper: &Value, directory: &Path) -> Result<(Value, Value)> {
    let started = Instant::now();
    let mut stats = json!({});
    let mut result = upper.clone();
    for key in ["data", "index"] {
        let source = Path::new(upper[key].as_str().context("private upper path")?);
        let mut input = File::open(source)?;
        let before = input.metadata()?;
        ensure!(before.is_file(), "private upper must be regular");
        let target = directory.join(format!("private-upper.{key}"));
        let mut output = OpenOptions::new().write(true).create_new(true).open(&target)?;
        let bytes = io::copy(&mut input, &mut output)?;
        output.set_permissions(fs::Permissions::from_mode(0o444))?;
        output.sync_all()?;
        let after = input.metadata()?;
        ensure!((before.len(), before.mtime(), before.mtime_nsec()) ==
                (after.len(), after.mtime(), after.mtime_nsec()), "private upper changed while copying");
        stats[key] = evidence(&before, &output.metadata()?, bytes)?;
        result[key] = json!(target);
    }
    File::open(directory)?.sync_all()?;
    stats["elapsed_ns"] = json!(started.elapsed().as_nanos() as u64);
    Ok((result, stats))
}

pub(crate) fn restore_upper(upper: &Value, native: &Path) -> Result<Value> {
    let started = Instant::now();
    let mut stats = json!({});
    let native = fs::canonicalize(native)?;
    let path = native.join("image.json");
    let config: Value = serde_json::from_slice(&fs::read(&path)?)?;
    for key in ["data", "index"] {
        let source = Path::new(upper[key].as_str().context("saved private upper")?);
        let target = fs::canonicalize(config["upper"][key].as_str().context("fresh private upper")?)?;
        ensure!(target.parent() == Some(native.as_path()), "fresh upper outside native directory");
        let bytes = fs::copy(source, &target)?;
        fs::set_permissions(&target, fs::Permissions::from_mode(0o644))?;
        File::open(&target)?.sync_all()?;
        stats[key] = evidence(&source.metadata()?, &target.metadata()?, bytes)?;
    }
    stats["elapsed_ns"] = json!(started.elapsed().as_nanos() as u64);
    Ok(stats)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn restore_accepts_directory_alias_but_rejects_escaped_upper() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let native = temp.path().join("native"); fs::create_dir(&native)?;
        let saved = temp.path().join("saved"); fs::create_dir(&saved)?;
        for key in ["data", "index"] {
            fs::write(native.join(key), b"fresh")?;
            fs::write(saved.join(key), b"saved")?;
        }
        let alias = temp.path().join("short");
        std::os::unix::fs::symlink(&native, &alias)?;
        let upper = json!({"data":saved.join("data"),"index":saved.join("index")});
        fs::write(native.join("image.json"), serde_json::to_vec(&json!({
            "upper":{"data":native.join("data"),"index":native.join("index")}
        }))?)?;
        restore_upper(&upper, &alias)?;
        assert_eq!(fs::read(native.join("data"))?, b"saved");
        let outside = temp.path().join("outside"); fs::write(&outside, b"untouched")?;
        fs::remove_file(native.join("data"))?;
        std::os::unix::fs::symlink(&outside, native.join("data"))?;
        assert!(restore_upper(&upper, &alias).is_err());
        assert_eq!(fs::read(outside)?, b"untouched");
        Ok(())
    }
    #[test]
    fn copies_are_private_and_parent_writes_do_not_change_snapshot() -> Result<()> {
        let temp = tempfile::tempdir()?;
        let source = temp.path().join("live");
        fs::create_dir(&source)?;
        fs::write(source.join("data"), b"before")?;
        fs::write(source.join("index"), b"index")?;
        let snapshot = temp.path().join("snapshot"); fs::create_dir(&snapshot)?;
        let saved = copy_upper(&json!({"data":source.join("data"),"index":source.join("index"),"mode":"hybrid"}), &snapshot)?;
        fs::write(source.join("data"), b"after!")?;
        assert_eq!(fs::read(saved["data"].as_str().unwrap())?, b"before");
        assert_eq!(saved["mode"], "hybrid");
        let branch = temp.path().join("branch"); fs::create_dir(&branch)?;
        let copy = copy_upper(&saved, &branch)?;
        assert_ne!(fs::metadata(copy["data"].as_str().unwrap())?.ino(), fs::metadata(saved["data"].as_str().unwrap())?.ino());
        assert!(copy_upper(&saved, &branch).is_err());
        let native = temp.path().join("native"); fs::create_dir(&native)?;
        fs::write(native.join("data"), b"empty")?;
        fs::write(native.join("index"), b"empty")?;
        fs::write(native.join("image.json"), serde_json::to_vec(&json!({
            "upper":{"data":native.join("data"),"index":native.join("index")}
        }))?)?;
        restore_upper(&saved, &native)?;
        assert_eq!(fs::read(native.join("data"))?, b"before");
        assert_eq!(fs::read(native.join("index"))?, b"index");
        fs::write(native.join("data"), b"child write")?;
        assert_eq!(fs::read(saved["data"].as_str().unwrap())?, b"before");
        assert_eq!(fs::read(source.join("data"))?, b"after!");
        Ok(())
    }
}
