"""Private opt19-next kernel, request probe and Firecracker, preserving the W install."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import build
from .build import HERE, ROOT, manifest

BUILD = ROOT / "build/opt19-next"
VMM = BUILD / "vendor/firecracker"
GUEST = BUILD / "kernel"
BASE = ROOT / "build/opt19/integrated"
TARGET = "x86_64-unknown-linux-musl"
SECCOMP = f"resources/seccomp/{TARGET}.json"
RUST_FILES = ("devices/idax.rs", "vstate/memory.rs")


def kernel():
    build.BUILD, build.OUT, build.TREE = BUILD, GUEST, BUILD / "vendor/linux"
    build.kernel()


def probes():
    dest = BUILD / "probe"
    dest.mkdir(exist_ok=True)
    shutil.copy2(HERE / "next_io.c", dest)
    (dest / "Makefile").write_text("obj-m := next_io.o\n")
    shutil.copy2(GUEST / "vmlinux.symvers", GUEST / "Module.symvers")
    cmd = ["make", "-s", "-j4", "-C", BUILD / "vendor/linux", f"O={GUEST}"]
    subprocess.run([*cmd, "modules_prepare"], check=True)
    subprocess.run([*cmd, f"M={dest}", "modules"], check=True)


def vmm_inputs():
    files = [HERE / "next_discard.rs", HERE / "next_memory.patch",
             ROOT / "vendor/firecracker" / SECCOMP,
             *(ROOT / "vendor/firecracker/src/vmm/src" / p for p in RUST_FILES)]
    return {str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest() for p in files}


def cargo(*args):
    env = dict(os.environ, CARGO_TARGET_DIR=str(BUILD / "firecracker-target"),
               CFLAGS_x86_64_unknown_linux_musl="-I" + str(ROOT / "build/integrated/musl-include"))
    subprocess.run(["cargo", *args], cwd=VMM, env=env, check=True)


def firecracker():
    original = ROOT / "vendor/firecracker"
    if not VMM.exists():
        shutil.copytree(original, VMM, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    shutil.copy2(original / SECCOMP, VMM / SECCOMP)
    src = VMM / "src/vmm/src"
    for name in RUST_FILES:
        shutil.copy2(original / "src/vmm/src" / name, src / name)
    shutil.copy2(HERE / "next_discard.rs", src / "devices")
    subprocess.run(["patch", "--batch", "--fuzz=0", "-p1", "-i", HERE / "next_memory.patch"],
                   cwd=VMM, check=True)
    cargo("build", "--offline", "--release", "--locked", "--target", TARGET, "-p", "firecracker")
    (BUILD / "vmm-inputs.json").write_text(json.dumps(vmm_inputs(), sort_keys=True))


def check_vmm():
    cargo("test", "--offline", "--locked", "--target", TARGET, "-p", "vmm",
          "--lib", "--", "held_", "test_discarded")


def install():
    parent = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    if (build.inputs() != json.loads((GUEST / "inputs.json").read_bytes())
            or vmm_inputs() != json.loads((BUILD / "vmm-inputs.json").read_bytes())):
        raise ValueError("stale guest or VMM build")
    with TemporaryDirectory(dir=BUILD) as tmp:
        stage = Path(tmp) / "integrated"
        shutil.copytree(BASE, stage, symlinks=True)
        for name in ("kernel", "firecracker"):
            path = parent["artifacts"][name]["path"]
            shutil.copy2(BUILD / path, stage / path)
        records = manifest.artifacts(stage, "integrated")
        info = dict(parent, parent_build_id=parent["build_id"], artifacts=records,
                    elf_ids=manifest.elf_ids(stage, records),
                    optimization_inputs={**build.inputs(), **vmm_inputs(),
                       str(Path(__file__).resolve().relative_to(ROOT.parent)): sha256(Path(__file__).read_bytes()).hexdigest()})
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        stage.rename(BUILD / "integrated")
    print(manifest.load_manifest(BUILD / "integrated/build-manifest.json", "integrated", verify=True)["build_id"])


if __name__ == "__main__":
    steps = {f.__name__: f for f in (kernel, probes, firecracker, check_vmm, install)}
    parser = argparse.ArgumentParser()
    parser.add_argument("parts", nargs="*")
    BUILD.mkdir(exist_ok=True)
    for part in parser.parse_args().parts or steps:
        steps[part]()
