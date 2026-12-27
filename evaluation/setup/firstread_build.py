"""Isolate demand-driven read batching on the verified indexed guest."""
from pathlib import Path
import shutil
import subprocess

from . import indexed_build as indexed, next_build, slim_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import FIRSTREAD_BUILD as NAME

BASE = ROOT / "build/standard-kvm-indexed/integrated"
PARENT = "1cfe06e9392750ce8f8c66a9631711d73e2ca4c10879cdee8fefda916091c328"
PATCH = standard_build.GUEST / "firstread.patch"
OBJECTS = ROOT / "build" / NAME / "objects"


def sources():
    base = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    if (base["build_id"] != PARENT or base["optimization_inputs"] != indexed.sources()[2]
            or manifest.file_sha256(BASE / "file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
        raise ValueError("unexpected indexed installation or sources")
    inputs = dict(base["optimization_inputs"])
    for p in (PATCH, Path(__file__).resolve()):
        inputs[str(p.relative_to(ROOT.parent))] = manifest.file_sha256(p)
    return BASE, base, inputs, dict(base["standard_kvm"], build=NAME, firstread=True), ()


def kernel(work, base):
    if not OBJECTS.exists():
        OBJECTS.mkdir()
        slim_build.kernel(OBJECTS, base)
    tree, out = OBJECTS / "vendor/linux", OBJECTS / "kernel"
    if (any(p.resolve() != p for p in (OBJECTS, tree, out))
            or manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256):
        raise ValueError("expected private slim objects")
    staged = indexed.driver(work)
    indexed.removal_hook(work, tree, staged)
    standard_build.apply(work, PATCH)
    for source in staged.iterdir():
        if source.suffix not in (".c", ".h", ".inc"):
            continue
        dest = tree / indexed.DRIVER / source.name
        if dest.resolve() != dest or not dest.is_file():
            raise ValueError(f"invalid driver path {dest}")
        if source.read_bytes() != dest.read_bytes():
            if source.name not in indexed.CHANGES | {"standard_stream.inc"}:
                raise ValueError(f"unexpected driver drift {source.name}")
            shutil.copyfile(source, dest)
    for goal in ("vmlinux", "modules_prepare"):
        subprocess.run(["make", "-s", "-j48", "-C", tree, f"O={out}", goal], check=True)
    if manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256:
        raise ValueError("guest config drift")
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    saved = next_build.BUILD, next_build.GUEST
    try:
        next_build.BUILD, next_build.GUEST = OBJECTS, out
        next_build.file_rq()
    finally:
        next_build.BUILD, next_build.GUEST = saved
    for path in ("kernel/vmlinux", "file_rq/file_rq.ko"):
        (work / path).parent.mkdir()
        shutil.copy2(OBJECTS / path, work / path)
        # The sandbox runs with reduced privileges, even with a private object tree.
        (work / path).chmod(0o755 if path.endswith("/vmlinux") else 0o644)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
