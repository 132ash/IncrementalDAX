"""Isolated one-slot diagnostic build with an unmodified opt19-next parent."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import next_build, version_build
from .next_build import ROOT, TARGET, manifest

BUILD = ROOT / "build/late-block-binding"
SRC = ROOT / "src/late-firecracker"


def inputs():
    tree = ROOT / "vendor/firecracker"
    files = [Path(__file__).resolve(), SRC / "slot.patch", SRC / "late.rs",
             ROOT / "scripts/env.sh", tree / "Cargo.lock", tree / "Cargo.toml",
             tree / "src/vmm/src/vstate/vm.rs", tree / "src/firecracker/build.rs"]
    return next_build.vmm_inputs() | {
        str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest() for p in files}


def vmm():
    before = inputs()
    BUILD.mkdir(exist_ok=True)
    env = dict(os.environ, CARGO_TARGET_DIR=str(BUILD / "firecracker-target"),
               CFLAGS_x86_64_unknown_linux_musl="-I" + str(ROOT / "build/integrated/musl-include"))
    with TemporaryDirectory(dir=BUILD) as tmp:
        tree = next_build.prepare_vmm(Path(tmp), env)
        subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", SRC / "slot.patch"],
                       cwd=tree, check=True)
        shutil.copy2(SRC / "late.rs", tree / "src/vmm/src/devices")
        seccomp = tree / next_build.SECCOMP
        rules = json.loads(seccomp.read_bytes())

        def rule(name, *args):
            return dict(syscall=name, comment="IDAX single reserved page", args=[
                dict(index=i, type=t, op="eq", val=value) for i, t, value in args])

        rules["vcpu"]["filter"].extend([
            rule("ioctl", (1, "dword", 0x4020AE46)),  # KVM_SET_USER_MEMORY_REGION
            rule("read", (2, "qword", 8)),
            rule("pread64", (2, "qword", 8)),
            rule("mmap", (1, "qword", 4096), (2, "dword", 3), (3, "dword", 18))])
        seccomp.write_text(json.dumps(rules))
        flags = ["--locked", "--offline", "--target", TARGET, "-j20", "--release"]
        subprocess.run(["cargo", "build", *flags, "-p", "firecracker"], cwd=tree, env=env, check=True)
        subprocess.run(["cargo", "test", *flags, "-p", "vmm", "--lib", "--", "--test-threads=1",
                        "late_tests", "held_", "test_discarded", "test_dirty_memory_ranges"],
                       cwd=tree, env=env, check=True)
    if inputs() != before:
        raise ValueError("VMM inputs changed during build")
    (BUILD / "vmm-inputs.json").write_text(json.dumps(before, sort_keys=True))


def install():
    from . import late_native, late_guest
    info = version_build.parent()
    records = {}
    for name, current in (("native", late_native.sources()), ("vmm", inputs()), ("guest", late_guest.inputs())):
        if json.loads((BUILD / (name + "-inputs.json")).read_bytes()) != current:
            raise ValueError("stale " + name)
        records.update(current)
    if (BUILD / "integrated").exists():
        raise FileExistsError("existing diagnostic installation")
    with TemporaryDirectory(dir=BUILD) as tmp:
        stage = Path(tmp) / "integrated"
        shutil.copytree(version_build.PARENT, stage, symlinks=True)
        for name in ("kernel", "firecracker", "idax-native"):
            path = info["artifacts"][name]["path"]
            shutil.copy2(BUILD / path, stage / path)
        artifacts = manifest.artifacts(stage, "integrated")
        info.update(parent_build_id=info["build_id"], artifacts=artifacts,
                    elf_ids=manifest.elf_ids(stage, artifacts), optimization_inputs=records)
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        stage.rename(BUILD / "integrated")
    print(manifest.load_manifest(BUILD / "integrated/build-manifest.json", "integrated", verify=True)["build_id"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("steps", nargs="+", choices=("vmm", "install"))
    for step in parser.parse_args().steps:
        {"vmm": vmm, "install": install}[step]()
