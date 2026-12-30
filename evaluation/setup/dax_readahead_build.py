"""Apply DAX-aware readahead to the independently verified shared reader."""
from pathlib import Path
import shutil
import subprocess

from . import combined_build, shared_reads_build, slim_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import DAX_RA_BUILD as NAME

PATCH = standard_build.GUEST / "dax-readahead.patch"
PARENT = "4612e8e282c3f6dad43017933b91b6692ace4c93fb831d318304ea8e36545d6e"


def sources():
    _, parent, inputs, flags, ancestors = shared_reads_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    if base["build_id"] != PARENT:
        raise ValueError("unexpected shared reader parent")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, dax_readahead=True), (parent, *ancestors)


def kernel(work, base):
    shared_reads_build.kernel(work, base)
    tree, out = work / "vendor/linux", work / "kernel"
    standard_build.apply(tree, PATCH)
    shutil.copyfile(tree / "drivers/block/idax/native_cache.h", tree / "include/linux/idax_native_cache.h")
    cmd = ["make", "-s", "-j48", "-C", tree, f"O={out}"]
    for goal in ("vmlinux", "modules_prepare"):
        subprocess.run([*cmd, goal], check=True)
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    subprocess.run([*cmd, f"M={work / 'file_rq'}", "modules"], check=True)
    if (manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256
            or manifest.file_sha256(work / "file_rq/file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]
            or " T idax_catalog_readahead\n" not in (out / "System.map").read_text()):
        raise ValueError("guest config, probe, or readahead entry mismatch")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
