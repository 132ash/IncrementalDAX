"""Rebuild the indexed handoff guest against the locked wake installation."""
import importlib.util
from pathlib import Path
import shutil
import subprocess

from . import build, fast_build, next_build, sequential_build, slim_build, sparse_build, standard_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-indexed"
BASE = ROOT / "build/standard-kvm-wake/integrated"
WAKE = "83b89b9a993dbbed6d71ffa387da8b0dfbfc765fa345efb36486eabffc2c8c33"
OBJECTS = ROOT / "build" / NAME / "objects"
DRIVER = Path("drivers/block/idax")
PATCH = build.DRIVER.parent / "patches/linux-indexed.patch"
FILEMAP = standard_build.TREE / "mm/filemap.c"
FILEMAP_SHA256 = "f565c2f631b10fbb4984f4c70ef06e0752c10616a156a9e4c4b35504624af6c3"
CHANGES = {"native_cache.c", "native_cache.h", "native_catalog.inc", "native_handoff.inc",
           "native_candidates.inc", "native_discard.inc", "native_ranges.inc"}


def sources():
    base = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    if (base["build_id"] != WAKE
            or manifest.file_sha256(BASE / "file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
        raise ValueError("unexpected wake installation or guest probe")
    original = base["optimization_inputs"]
    inputs = {k: manifest.file_sha256(ROOT.parent / k) for k in original}
    changed = {k for k in inputs if inputs[k] != original[k]}
    allowed = {str((build.DRIVER / name).relative_to(ROOT.parent)) for name in CHANGES}
    if changed != allowed or not build.inputs().items() <= inputs.items():
        raise ValueError(f"expected the complete indexed handoff changes, got {sorted(changed)}")
    if manifest.file_sha256(FILEMAP) != FILEMAP_SHA256:
        raise ValueError("unexpected opt19-next filemap source")
    for source in (Path(__file__).resolve(), FILEMAP, PATCH):
        inputs[str(source.relative_to(ROOT.parent))] = manifest.file_sha256(source)
    flags = dict(base["standard_kvm"], build=NAME, indexed=True)
    return BASE, base, inputs, flags, ()


def driver(work):
    """Apply the transport adapter before the standard-KVM patches, as in opt19-next."""
    target = work / DRIVER
    target.mkdir(parents=True)
    for source in build.DRIVER.iterdir():
        if source.suffix in (".c", ".inc", ".h"):
            shutil.copy2(source, target)
    (work / "src").symlink_to(ROOT / "src")
    (work / "build/integrated/patches").mkdir(parents=True)
    spec = importlib.util.spec_from_file_location("guest", ROOT / "scripts/apply-guest.py")
    guest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guest)
    guest.ROOT, guest.TARGET, guest.LAST = work, target, work / "last"
    guest.main()
    for name in fast_build.STREAM_FILES:
        shutil.copy2(standard_build.GUEST / name, target)
    for patch in (standard_build.GUEST / "guest.patch", fast_build.GUEST_PATCH, sequential_build.PATCH):
        standard_build.apply(work, patch)
    return target


def removal_hook(work, tree, staged):
    """Generate the exact patched file even when rebuilding from cached objects."""
    filemap = work / "mm/filemap.c"
    filemap.parent.mkdir()
    shutil.copyfile(FILEMAP, filemap)
    standard_build.apply(work, PATCH)
    for source, dest, original in (
            (filemap, tree / "mm/filemap.c", FILEMAP),
            (staged / "native_cache.h", tree / "include/linux/idax_native_cache.h",
             standard_build.TREE / "include/linux/idax_native_cache.h")):
        if dest.resolve() != dest or not dest.is_file():
            raise ValueError(f"unexpected guest path {dest}")
        if dest.read_bytes() != source.read_bytes():
            if dest.read_bytes() != original.read_bytes():
                raise ValueError(f"unexpected guest source drift at {dest}")
            shutil.copyfile(source, dest)


def kernel(work, base):
    if not OBJECTS.exists():
        OBJECTS.mkdir()
        slim_build.kernel(OBJECTS, base)
    tree, out = OBJECTS / "vendor/linux", OBJECTS / "kernel"
    if (OBJECTS.resolve() != OBJECTS or tree.resolve() != tree or out.resolve() != out
            or manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256):
        raise ValueError("expected private slim guest objects")
    staged = driver(work)
    removal_hook(work, tree, staged)
    for source in staged.iterdir():
        if source.suffix not in (".c", ".inc", ".h"):  # patch may retain an .orig on offset
            continue
        dest = tree / DRIVER / source.name
        if dest.resolve() != dest or not dest.is_file():
            raise ValueError(f"unexpected driver path {dest}")
        if source.name in CHANGES:
            # Touch the source even when the repository mtime predates the cached object.
            shutil.copyfile(source, dest)
        elif source.read_bytes() != dest.read_bytes():
            raise ValueError(f"driver drift outside indexed handoff: {source.name}")
    for goal in ("vmlinux", "modules_prepare"):
        subprocess.run(["make", "-s", "-j48", "-C", tree, f"O={out}", goal], check=True)
    if manifest.file_sha256(out / ".config") != slim_build.CONFIG_SHA256:
        raise ValueError("guest configuration drift")
    shutil.copy2(out / "vmlinux.symvers", out / "Module.symvers")
    previous = next_build.BUILD, next_build.GUEST
    try:
        next_build.BUILD, next_build.GUEST = OBJECTS, out
        next_build.file_rq()
    finally:
        next_build.BUILD, next_build.GUEST = previous
    for name in ("kernel/vmlinux", "file_rq/file_rq.ko"):
        (work / name).parent.mkdir()
        shutil.copy2(OBJECTS / name, work / name)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, kernel, {"kernel"})
