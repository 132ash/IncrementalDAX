"""Isolate the 128 KiB restore ordering trial from the first standard guest."""
from pathlib import Path
import json
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import build_hf_zero, host_build, next_build, standard_build
from .next_build import ROOT, TARGET, manifest
from evaluation.workloads.runner.backends import HOST_PARENT, STANDARD_BUILD

NAME = "standard-kvm-restore"
BUILD = ROOT / "build" / NAME
BASE = ROOT / "build" / STANDARD_BUILD / "integrated"
PATCH = standard_build.VMM / "restore.patch"


def sources():
    base = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    if (base.get("parent_build_id") != HOST_PARENT
            or base["standard_kvm"]["build"] != STANDARD_BUILD
            or base["standard_kvm"]["file_rq_sha256"] != manifest.file_sha256(BASE / "file_rq.ko")
            or base["optimization_inputs"] != standard_build.inputs(True)):
        raise ValueError("wrong standard guest, probe or parent inputs")
    changes = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p)
               for p in (PATCH, Path(__file__).resolve())}
    return base, base["optimization_inputs"] | changes


def build():
    BUILD.mkdir(exist_ok=True)
    if (BUILD / "integrated").exists():
        raise FileExistsError("keep existing restore experiment")
    base, inputs = sources()
    with TemporaryDirectory(dir=BUILD) as directory:
        work = Path(directory)
        cache = work / "firecracker-target"
        shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
        env = build_hf_zero.environment(cache, base)
        tree = next_build.prepare_vmm(work, env)
        for patch in (host_build.PATCH, standard_build.VMM / "prefault.patch", PATCH):
            standard_build.apply(tree, patch)
        shutil.copy2(standard_build.VMM / "prefault.rs", tree / "src/vmm/src/devices")
        tests = ["standard_restore", "standard_prefault", "host_source_policy",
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
        if (changed != {"firecracker"} or (base, inputs) != sources()
                or manifest.file_sha256(stage / "file_rq.ko") != base["standard_kvm"]["file_rq_sha256"]):
            raise ValueError("unexpected artifacts or changed restore inputs")
        info = dict(base, artifacts=artifacts, optimization_inputs=inputs, elf_ids=manifest.elf_ids(stage, artifacts),
                    standard_kvm=dict(base["standard_kvm"], build=NAME, restore_order="longest",
                                      standard_build_id=base["build_id"]))
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        stage.rename(BUILD / "integrated")
    print(NAME, info["build_id"], flush=True)


if __name__ == "__main__":
    build()
