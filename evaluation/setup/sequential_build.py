"""Build only the sequential guest and probe on the verified fast VMM."""
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import fast_build, next_build, standard_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-sequential"
BUILD = ROOT / "build" / NAME
BASE = fast_build.BUILD / "integrated"
PATCH = standard_build.GUEST / "sequential.patch"


def sources():
    restore, expected, ancestors = fast_build.sources()
    base = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    probe_sha = manifest.file_sha256(BASE / "file_rq.ko")
    changed = {k for k, v in base["artifacts"].items() if v["sha256"] != restore["artifacts"][k]["sha256"]}
    if (base["parent_build_id"] != restore["parent_build_id"] or base["optimization_inputs"] != expected
            or changed != {"kernel", "firecracker"}
            or base["standard_kvm"] != dict(restore["standard_kvm"], build=fast_build.NAME,
                                           restore_build_id=restore["build_id"], fast_path=True,
                                           file_rq_sha256=probe_sha)):
        raise ValueError("unexpected fast guest, probe, VMM or source list")
    # The input stream implementation and the two preceding patches are already locked by fast_build.
    paths = [line.split("\t", 1)[0] for line in PATCH.read_text().splitlines() if line.startswith(("--- ", "+++ "))]
    if paths != ["--- a/drivers/block/idax/standard_stream.inc", "+++ b/drivers/block/idax/standard_stream.inc"]:
        raise ValueError("expected a guest stream-only change")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p) for p in (PATCH, Path(__file__).resolve())}
    return base, expected | extra, (restore, *ancestors)


def kernel(work):
    tree, out = work / "vendor/linux", work / "kernel"
    shutil.copytree(standard_build.TREE, tree, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for name in fast_build.STREAM_FILES:
        shutil.copy2(standard_build.GUEST / name, tree / "drivers/block/idax")
    standard_build.apply(tree, standard_build.GUEST / "guest.patch")
    standard_build.apply(tree, fast_build.GUEST_PATCH)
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


def build():
    BUILD.mkdir(exist_ok=True)
    dest = BUILD / "integrated"
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("keep existing sequential installation")
    before = sources()
    base, inputs, _ = before
    with TemporaryDirectory(dir=BUILD) as directory:
        work = Path(directory)
        kernel(work)
        previous = next_build.BUILD, next_build.GUEST
        try:
            next_build.BUILD, next_build.GUEST = work, work / "kernel"
            next_build.file_rq()
        finally:
            next_build.BUILD, next_build.GUEST = previous
        stage = work / "integrated"
        shutil.copytree(BASE, stage, symlinks=True)
        path = base["artifacts"]["kernel"]["path"]
        shutil.copy2(work / path, stage / path)
        probe = work / "file_rq/file_rq.ko"
        probe_sha = manifest.file_sha256(probe)
        shutil.copy2(probe, stage / probe.name)
        artifacts = manifest.artifacts(stage, "integrated")
        changed = {k for k, v in artifacts.items() if v["sha256"] != base["artifacts"][k]["sha256"]}
        if (changed != {"kernel"} or before != sources()
                or manifest.file_sha256(stage / probe.name) != probe_sha):
            raise ValueError("unexpected artifacts or changed inputs")
        info = dict(base, artifacts=artifacts, optimization_inputs=inputs, elf_ids=manifest.elf_ids(stage, artifacts),
                    standard_kvm=dict(base["standard_kvm"], build=NAME, file_rq_sha256=probe_sha,
                                      fast_build_id=base["build_id"], sequential=True))
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        stage.rename(dest)
    print(NAME, info["build_id"], probe_sha, flush=True)


if __name__ == "__main__":
    build()
