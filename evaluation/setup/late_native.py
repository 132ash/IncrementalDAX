"""Build the single-page experiment against an isolated copy of integrated storage."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import version_build
from .next_build import ROOT

BUILD = ROOT / "build/late-block-binding"
CODE = ROOT / "src/late-storage"


def sources():
    paths = [Path(__file__).resolve(), *CODE.glob("*.rs")]
    return {**version_build.sources(), **{
        str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest() for p in paths}}


def install(work):
    """Touch only generated files in the disposable tree."""
    tree = work / "vendor/agentenv/storage/overlaybd/src"
    layer = tree / "lsmt/file/readwrite.rs"
    image = tree / "image/image_file.rs"
    local = tree / "backend/local.rs"
    service = work / "build/integrated/native-support/native.rs"

    def edit(path, old, new, count=1):
        text = path.read_text()
        if text.count(old) != count:
            raise ValueError(f"unrecognized {path.name} anchor {old[:60]}")
        path.write_text(text.replace(old, new))

    for path, name in ((local, "late_count"), (layer, "late_layer"), (image, "late_image"), (service, "late")):
        shutil.copy2(CODE / f"{name}.rs", path.parent)
        with path.open("a") as out:
            out.write(f'\n#[path = "{name}.rs"]\nmod {name};\n')
    shutil.copy2(CODE / "late_tests.rs", service.parent)

    edit(local, "pub struct LocalFile {", """pub use late_count::LateCount;
pub struct LocalFile {
    pub(crate) late_count: Arc<LateCount>,""")
    edit(local, "        Ok(LocalFile {", """        Ok(LocalFile {
            late_count: Arc::default(),""")
    for signature, buf in (
            ("        self.inner.write_at_sync_pwrite(offset, buf)", "buf"),
            ("        self.inner.write_at_sync(offset, buf)", "buf"),
            ('        self.offload("write_bytes_at", move |inner| {', "data"),
            ("        Box::pin(self.inner.write_at_via(ctx.ring(), offset, data))", "data"),
            ("        Box::pin(async move {\n            self.inner\n                .write_bytes_at_via", "data")):
        edit(local, signature, f"        self.observe(offset, {buf}.len());\n" + signature)

    edit(layer, "    rw_data_append_offset: AtomicU64,",
         "    late_offset: AtomicU64,\n    rw_data_append_offset: AtomicU64,")
    edit(layer, "            sealed: AtomicBool::new(false),",
         "            sealed: AtomicBool::new(false),\n            late_offset: AtomicU64::new(0),", 2)
    edit(layer, "                for fragment in fragments {\n                    match fragment {",
         """                for fragment in fragments {
                    match self.protect_late(fragment, current_offset) {""")

    edit(service, "struct Counters {", "struct Counters {\n    late: late::Audit,")
    edit(service, "    fn check_upper(&self) -> Result<()> {", """    fn check_upper(&self) -> Result<()> {
        self.stats.late.check()?;""")
    edit(service, """                let n = self
                    .image
                    .write_at_with_ctx(IoCtx::new(ring), offset, buffer.subslice(0, len))
                    .await?;""", """                let completion = self.image
                    .write_at_with_ctx(IoCtx::new(ring), offset, buffer.subslice(0, len)).await;
                self.stats.late.write(offset, len, matches!(completion, Ok(n) if n == len));
                let n = completion?;""")
    edit(service, "    ImageFile::recover_native_snapshot(", """    late::check_reopen(directory)?;
    ImageFile::recover_native_snapshot(""")
    edit(service, '                            Some("metrics") =>', '''                            Some("late-reserve") =>
                                runtime.block_on(late::reserve(target.clone(), directory)),
                            Some("late-status") => runtime.block_on(async {
                                let _guard = target.barrier.write().await;
                                Ok(target.stats.late.status(request["logical"].as_u64())?.into())
                            }),
                            Some("metrics") =>''')
    edit(service, "                                let snapshot = target",
         """                                late::pre_seal(&target)?;
                                let snapshot = target""")
    edit(service, "                                let mut reply = serde_json::to_value(&snapshot)?;",
         """                                late::sealed(&target, directory);
                                let mut reply = serde_json::to_value(&snapshot)?;""")


def native():
    BUILD.mkdir(exist_ok=True)
    before = sources()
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
        for cmd in ("test", "build"):
            subprocess.run(["cargo", cmd, "--offline", "--locked", "--release", "--bin", "idax-native"],
                           cwd=work, check=True, env=dict(os.environ, CARGO_TARGET_DIR=str(BUILD / "cargo"),
                                                         CARGO_BUILD_JOBS="20", RUST_TEST_THREADS="1"))
    if sources() != before:
        raise ValueError("native inputs changed during build")
    (BUILD / "native-inputs.json").write_text(json.dumps(before, sort_keys=True))


if __name__ == "__main__":
    native()
