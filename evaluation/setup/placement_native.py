"""Experiment with bounded placement of out-of-order Hybrid payloads."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import version_build
from .next_build import ROOT, manifest

BUILD = ROOT / "build/standard-kvm-placement"
CODE = ROOT / "src/agentenv-standard/placement.rs"


def sources():
    return version_build.sources() | {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
                                      for p in (CODE, Path(__file__).resolve())}


def edit(file, old, new):
    text = file.read_text()
    if text.count(old) != 1:
        raise ValueError("unexpected storage anchor " + old[:80])
    file.write_text(text.replace(old, new))


def install(work):
    lsmt = work / "vendor/agentenv/storage/overlaybd/src/lsmt"
    layer, index = lsmt / "file/readwrite.rs", lsmt / "index.rs"
    (lsmt / "placement.rs").write_text(CODE.read_text().split("#[cfg(test)]", 1)[0])
    # The mutable state shares the existing lock. No lock or allocation is added
    # to the hot path and no derived placement state is ever serialized.
    edit(index, "pub struct ComboIndex {", """#[path = "placement.rs"]
pub(crate) mod placement;

pub struct ComboIndex {
    pub(crate) placement: Option<placement::Stream>,""")
    edit(index, "        Self { upper, lower }",
         "        Self { upper, lower, placement: Some(placement::Stream::empty()) }")
    edit(layer, "                let fragments = Self::plan_hybrid_write",
         "                let mut stream = idx.placement.take();\n                let fragments = Self::plan_hybrid_write")
    edit(layer, "                let mut next_append_offset = None;\n", "")
    edit(layer, """                            let phys_offset = match next_append_offset {
                                Some(offset) => offset,
                                None => self.data_append_offset()?,
                            };""", """                            let cursor = self.data_append_offset()?;
                            let (phys_offset, advance) = crate::lsmt::index::placement::place(
                                &mut stream, cursor, logical_offset, len,
                            );""")
    edit(layer, "                            self.advance_data_append_offset(phys_offset, len)?;",
         """                            if advance != 0 {
                                self.advance_data_append_offset(cursor, advance)?;
                            }""")
    edit(layer, """                            next_append_offset = Some(
                                phys_offset
                                    .checked_add(len as u64)
                                    .context("hybrid append offset overflow")?,
                            );
""", "")
    edit(layer, """                for m_mem in inserted_mappings {
                    idx.insert(m_mem);
                }""", """                for m_mem in inserted_mappings {
                    idx.insert(m_mem);
                }
                idx.placement = stream;""")
    edit(layer, """            let mut idx = self.index.write().await;
            idx.insert(m_mem);""", """            let mut idx = self.index.write().await;
            let mut stream = idx.placement.take();
            if let Some(s) = &mut stream { s.interrupt(); }
            idx.insert(m_mem);""")
    edit(layer, "            current_offset += step_bytes;",
         "            idx.placement = stream;\n            current_offset += step_bytes;")
    edit(layer, """        let end = self
            .index
            .read()
            .await
            .upper""", """        let mut idx = self.index.write().await;
        idx.placement = None;
        let end = idx.upper""")
    edit(layer, """    async fn sync(&self) -> Result<()> {
        self.flush_group_commit().await?;""", """    async fn sync(&self) -> Result<()> {
        let result = async {
        self.flush_group_commit().await?;""")
    edit(layer, """        Ok(())
    }

    #[cfg(feature = "io-uring")]
    fn read_at_with_ctx""", """        Ok(())
        }.await;
        if result.is_err() { self.index.write().await.placement = None; }
        result
    }

    #[cfg(feature = "io-uring")]
    fn read_at_with_ctx""")
    shutil.copy2(CODE, work / "src/storage/placement.rs")
    with (work / "src/storage/compact_tests.rs").open("a") as out:
        out.write('\n#[path = "placement.rs"]\nmod placement;\n')


def native():
    before = sources()
    BUILD.mkdir(exist_ok=True)
    binary = BUILD / "cargo/release/idax-native"
    if binary.exists() or (BUILD / "native-inputs.json").exists():
        raise FileExistsError("keep existing native installation")
    with TemporaryDirectory(dir=BUILD) as tmp:
        work = Path(tmp) / ROOT.name
        (Path(tmp) / "idaxfs").symlink_to(ROOT.parent / "idaxfs")
        (work / "build/integrated/patches").mkdir(parents=True)
        for name in ("Cargo.toml", "Cargo.lock"):
            shutil.copy2(ROOT / name, work / name)
        for name in ("scripts", "src/storage", "src/agentenv", "vendor/agentenv",
                     "build/integrated/storage-integration-base", "build/integrated/storage-integration-last"):
            shutil.copytree(ROOT / name, work / name, symlinks=True,
                            ignore=shutil.ignore_patterns(".git", "target", "__pycache__"))
        subprocess.run(["/usr/bin/python3", "-B", work / "scripts/apply-storage.py"], check=True)
        install(work)
        cache = Path(tmp) / "cargo"
        shutil.copytree(ROOT / "build/integrated/cargo", cache, symlinks=True)
        env = dict(os.environ, CARGO_TARGET_DIR=str(cache), CARGO_BUILD_JOBS="20", RUST_TEST_THREADS="1")
        flags = ["--offline", "--locked", "--release", "--bin", "idax-native"]
        test = subprocess.run(["cargo", "test", *flags], cwd=work, env=env, text=True, stdout=subprocess.PIPE)
        print(test.stdout, flush=True)
        test.check_returncode()
        if sum("placement::" in s and s.endswith(" ... ok") for s in test.stdout.splitlines()) < 4:
            raise ValueError("placement regression tests missing")
        subprocess.run(["cargo", "build", *flags], cwd=work, check=True, env=env)
        if sources() != before:
            raise ValueError("storage inputs changed during build")
        binary.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cache / "release/idax-native", binary)
        (BUILD / "native-inputs.json").write_text(json.dumps(before, sort_keys=True))
        print(manifest.file_sha256(binary))


if __name__ == "__main__":
    native()
