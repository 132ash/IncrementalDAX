"""Add guest checkpoint cache eviction to a private copy of the stream guest."""
from pathlib import Path
import shutil
import subprocess

from . import combined_build, firstread_build, indexed_build, slim_build, sparse_build, standard_build, stream_build
from .next_build import HERE, ROOT, manifest
from evaluation.workloads.runner.backends import CLEAR_BUILD as NAME

PATCH = standard_build.GUEST / "clear.patch"
SOURCE = standard_build.GUEST / "clear.inc"
PROBE = HERE.parent / "checkpoint/probes/clear.patch"


def sources():
    _, parent, inputs, flags, ancestors = stream_build.sources()
    path, base = combined_build.installed(parent, inputs, flags, {"kernel"})
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
             for p in (Path(__file__).resolve(), PATCH, SOURCE, PROBE)}
    return path, base, inputs | extra, dict(flags, build=NAME, clear=True), (parent, *ancestors)


def kernel(work, base):
    # All objects live in the installer's private temporary tree.
    slim_build.kernel(work, base)
    tree, out = work / "vendor/linux", work / "kernel"
    staged = indexed_build.driver(work)
    indexed_build.removal_hook(work, tree, staged)
    for patch in (firstread_build.PATCH, stream_build.PATCH):
        standard_build.apply(work, patch)
    for source in staged.iterdir():
        if source.suffix not in (".c", ".h", ".inc"):
            continue
        dest = tree / indexed_build.DRIVER / source.name
        if dest.read_bytes() != source.read_bytes():
            if source.name not in indexed_build.CHANGES | {"standard_stream.inc"}:
                raise ValueError("unexpected driver drift " + source.name)
            shutil.copyfile(source, dest)

    standard_build.apply(tree, PATCH)
    shutil.copyfile(SOURCE, tree / "mm/idax_clear.inc")
    cmd = ["make", "-s", "-j48", "-C", tree, f"O={out}"]
    for goal in ("vmlinux", "modules_prepare"):
        subprocess.run([*cmd, goal], check=True)
    if manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256:
        raise ValueError("guest configuration drift")
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    standard_build.apply(work / "file_rq", PROBE)
    subprocess.run([*cmd, f"M={work / 'file_rq'}", "modules"], check=True)
    if " t idax_clear_cache\n" not in (out / "System.map").read_text():
        raise ValueError("missing guest clear probe boundary")


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
