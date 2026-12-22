"""Build the page reporting guest and probe on the verified sparse VMM."""
from pathlib import Path
import shutil
import subprocess

from . import fast_build, next_build, sequential_build, sparse_build, standard_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-report"
PATCH = standard_build.GUEST / "report.patch"


def sources():
    path, base, expected, flags, ancestors = sparse_build.sparse_parent()
    paths = {line[6:].split("\t", 1)[0] for line in PATCH.read_text().splitlines()
             if line.startswith(("--- a/", "+++ b/"))}
    if paths != {"mm/page_reporting.c", "mm/page_reporting.h", "mm/page_alloc.c", "mm/mm_init.c"}:
        raise ValueError("expected a guest page reporting change")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (PATCH, Path(__file__).resolve(), *(standard_build.TREE / name for name in paths))}
    metadata = dict(flags, build=NAME, sparse_build_id=base["build_id"], report=True)
    return path, base, expected | extra, metadata, ancestors


def kernel(work, _base):
    tree, out = work / "vendor/linux", work / "kernel"
    shutil.copytree(standard_build.TREE, tree, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for name in fast_build.STREAM_FILES:
        shutil.copy2(standard_build.GUEST / name, tree / "drivers/block/idax")
    standard_build.apply(tree, standard_build.GUEST / "guest.patch")
    standard_build.apply(tree, fast_build.GUEST_PATCH)
    standard_build.apply(tree, sequential_build.PATCH)
    standard_build.apply(tree, PATCH)
    out.mkdir()
    config = next_build.GUEST / ".config"
    shutil.copy2(config, out / ".config")
    cmd = ["make", "-s", "-j64", "-C", tree, f"O={out}"]
    for goal in ("olddefconfig", "vmlinux", "modules_prepare"):
        subprocess.run([*cmd, goal], check=True)
    if (out / ".config").read_bytes() != config.read_bytes():
        raise ValueError("guest kernel configuration drift")
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    previous = next_build.BUILD, next_build.GUEST
    try:
        next_build.BUILD, next_build.GUEST = work, work / "kernel"
        next_build.file_rq()
    finally:
        next_build.BUILD, next_build.GUEST = previous


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
