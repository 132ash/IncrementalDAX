"""Add bounded file advice to the restore VMM, keeping its installed guest."""
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import build_hf_zero, host_build, next_build, restore_build, standard_build
from .next_build import ROOT, TARGET, manifest

NAME = "standard-kvm-cold"
BUILD = ROOT / "build" / NAME
BASE = restore_build.BUILD / "integrated"
PATCH = standard_build.VMM / "cold.patch"


def sources():
    """Verify the original installations and reconstruct the restore input list."""
    parent = standard_build.parent()
    hints = manifest.load_manifest(standard_build.HINTS / "build-manifest.json", "integrated", verify=True)
    guest, expected = restore_build.sources()
    base = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    if (hints["optimization_inputs"] != standard_build.inputs(False)
            or hints["parent_build_id"] != base["parent_build_id"] or base["parent_build_id"] != parent["build_id"]
            or base["standard_kvm"] != dict(guest["standard_kvm"], build=restore_build.NAME,
                                           restore_order="longest", standard_build_id=guest["build_id"])
            or base["artifacts"]["kernel"]["sha256"] != guest["artifacts"]["kernel"]["sha256"]
            or base["optimization_inputs"] != expected):
        raise ValueError("unexpected restore guest, parent or source list")
    for path, info in ((standard_build.HINTS, hints), (BASE, base)):
        if manifest.file_sha256(path / "file_rq.ko") != info["standard_kvm"]["file_rq_sha256"]:
            raise ValueError("changed guest probe")
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p) for p in (PATCH, Path(__file__).resolve())}
    return base, expected | extra, (parent, hints, guest)


def build():
    BUILD.mkdir(exist_ok=True)
    dest = BUILD / "integrated"
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("keep existing cold read installation")
    before = sources()
    base, inputs, _ = before
    with TemporaryDirectory(dir=BUILD) as directory:
        work = Path(directory)
        cache = work / "firecracker-target"
        shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
        env = build_hf_zero.environment(cache, base)
        tree = next_build.prepare_vmm(work, env)
        for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", restore_build.PATCH):
            standard_build.apply(tree, patch)
        shutil.copy2(standard_build.VMM / "prefault.rs", tree / "src/vmm/src/devices")
        standard_build.apply(tree, PATCH)
        tests = ["standard_cold", "standard_restore", "standard_prefault", "host_source_policy",
                 "held_", "test_discarded", "test_dirty_memory_ranges"]
        flags = ["--locked", "--offline", "--target", TARGET, "-j20"]
        output = subprocess.check_output(["cargo", "test", *flags, "-p", "vmm", "--lib", "--", *tests],
                                         cwd=tree, env=env, text=True)
        print(output, flush=True)
        if any(not any(test in line and line.endswith(" ... ok") for line in output.splitlines()) for test in tests):
            raise ValueError("missing VMM test")
        subprocess.run(["cargo", "build", *flags, "--release", "-p", "firecracker"],
                       cwd=tree, env=env, check=True)
        stage = work / "integrated"
        shutil.copytree(BASE, stage, symlinks=True)
        binary = base["artifacts"]["firecracker"]["path"]
        shutil.copy2(work / binary, stage / binary)
        artifacts = manifest.artifacts(stage, "integrated")
        changed = {k for k, v in artifacts.items() if v["sha256"] != base["artifacts"][k]["sha256"]}
        if (changed != {"firecracker"} or before != sources()
                or manifest.file_sha256(stage / "file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
            raise ValueError("unexpected artifacts or changed inputs")
        info = dict(base, artifacts=artifacts, optimization_inputs=inputs, elf_ids=manifest.elf_ids(stage, artifacts),
                    standard_kvm=dict(base["standard_kvm"], build=NAME, file_advice="madvise",
                                      restore_build_id=base["build_id"]))
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        stage.rename(dest)
    print(NAME, info["build_id"], flush=True)


if __name__ == "__main__":
    build()
