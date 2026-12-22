"""Build a demand-only sequential source window on the verified combined VMM."""
from pathlib import Path
import shutil
import subprocess

from . import combined_build, fast_build, next_build, report_build, sequential_build, sparse_build, standard_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-window"
PATCH = standard_build.GUEST / "window.patch"


def sources():
    _, report, inputs, flags, ancestors = combined_build.sources()
    path, base = combined_build.installed(report, inputs, flags, {"firecracker"})
    paths = {line[6:].split("\t", 1)[0] for line in PATCH.read_text().splitlines()
             if line.startswith(("--- a/", "+++ b/"))}
    if paths != {"drivers/block/idax/" + name for name in
                 ("native_cache.c", "native_catalog.inc", "standard_stream.inc")}:
        raise ValueError("unexpected source window patch inputs")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p) for p in (PATCH, Path(__file__).resolve())}
    metadata = dict(flags, build=NAME, combined_build_id=base["build_id"], window=True)
    return path, base, inputs | extra, metadata, (report, *ancestors)


def kernel(work, _base):
    tree, out = work / "vendor/linux", work / "kernel"
    shutil.copytree(standard_build.TREE, tree, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for name in fast_build.STREAM_FILES:
        shutil.copy2(standard_build.GUEST / name, tree / "drivers/block/idax")
    for patch in (standard_build.GUEST / "guest.patch", fast_build.GUEST_PATCH,
                  sequential_build.PATCH, report_build.PATCH, PATCH):
        standard_build.apply(tree, patch)
    out.mkdir()
    config = next_build.GUEST / ".config"
    shutil.copy2(config, out / ".config")
    cmd = ["make", "-s", "-j40", "-C", tree, f"O={out}"]
    for goal in ("olddefconfig", "vmlinux", "modules_prepare"):
        subprocess.run([*cmd, goal], check=True)
    if (out / ".config").read_bytes() != config.read_bytes():
        raise ValueError("guest kernel configuration drift")
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    previous = next_build.BUILD, next_build.GUEST
    try:
        next_build.BUILD, next_build.GUEST = work, out
        next_build.file_rq()
    finally:
        next_build.BUILD, next_build.GUEST = previous


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
