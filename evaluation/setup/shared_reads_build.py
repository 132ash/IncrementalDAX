"""Build the opt-in shared reader on the verified clear guest."""
from pathlib import Path
import shutil
import subprocess

from . import clear_build, combined_build, slim_build, sparse_build, standard_build
from .next_build import ROOT, manifest
from evaluation.workloads.runner.backends import SHARED_READS_BUILD as NAME

PATCH = standard_build.GUEST / "shared-reads.patch"
PARENT = "0ff3a448c960dfacf6ac724b4d816c2548a397ba717c545e4dc19c04fe4b9548"


def sources():
    _, parent, inputs, flags, ancestors = clear_build.sources()
    # clear rebuilds the probe at installation, after sources() returns.
    probe = ROOT / "build" / clear_build.NAME / "integrated/file_rq.ko"
    flags = dict(flags, file_rq_sha256=manifest.file_sha256(probe))
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    if base["build_id"] != PARENT:
        raise ValueError("unexpected clear parent")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH)}
    return path, base, inputs | extra, dict(flags, build=NAME, shared_reads=True), (parent, *ancestors)


def kernel(work, base):
    clear_build.kernel(work, base)
    tree, out = work / "vendor/linux", work / "kernel"
    # vmlinux embeds the build time. Lock the parent manifest, config and probe.
    if (manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256
            or manifest.file_sha256(work / "file_rq/file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
        raise ValueError("clear config or probe changed before patch")
    standard_build.apply(tree, PATCH)
    shutil.copyfile(tree / "drivers/block/idax/native_cache.h", tree / "include/linux/idax_native_cache.h")
    cmd = ["make", "-s", "-j48", "-C", tree, f"O={out}"]
    for goal in ("vmlinux", "modules_prepare"):
        subprocess.run([*cmd, goal], check=True)
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    subprocess.run([*cmd, f"M={work / 'file_rq'}", "modules"], check=True)
    if manifest.file_sha256(work / "file_rq/file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]:
        raise ValueError("probe changed on shared reader")
    if manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256:
        raise ValueError("guest configuration drift")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
