"""Private opt19-next kernel, request probe and Firecracker, preserving the W install."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import build, build_hf_zero
from .build import HERE, ROOT, manifest

BUILD = ROOT / "build/opt19-next"
GUEST = BUILD / "kernel"
BASE = ROOT / "build/opt19/integrated"
TARGET = "x86_64-unknown-linux-musl"
SECCOMP = f"resources/seccomp/{TARGET}.json"
RUST_FILES = ("devices/idax.rs", "vstate/memory.rs")


def kernel():
    build.BUILD, build.OUT, build.TREE = BUILD, GUEST, BUILD / "vendor/linux"
    build.kernel()


def probes(ownership=False):
    dest = BUILD / "probe"
    dest.mkdir(exist_ok=True)
    shutil.copy2(HERE / "next_io.c", dest)
    rules = "obj-m := next_io.o\n"
    if ownership:
        source = HERE.parent / "checkpoint/probes"
        for name in ("probe.c", "ownership.h", "writeback.h"):
            shutil.copy2(source / name, dest)
        rules += "obj-m += ownership.o\nownership-y := probe.o\nCFLAGS_probe.o += -DIDAX_OWNERSHIP\n"
    (dest / "Makefile").write_text(rules)
    shutil.copy2(GUEST / "vmlinux.symvers", GUEST / "Module.symvers")
    cmd = ["make", "-s", "-j4", "-C", BUILD / "vendor/linux", f"O={GUEST}"]
    subprocess.run([*cmd, "modules_prepare"], check=True)
    subprocess.run([*cmd, f"M={dest}", "modules"], check=True)


def ownership():
    probes(ownership=True)


def large_probe(name, flags=""):
    """Keep different guest event formats in separate build directories."""
    dest = BUILD / name
    dest.mkdir(exist_ok=True)
    for source in ("probe.c", "ownership.h", "writeback.h"):
        shutil.copy2(HERE.parent / "checkpoint/probes" / source, dest)
    if name == "branches":
        shutil.copy2(HERE.parent / "checkpoint/probes/branches.h", dest)
    (dest / "Makefile").write_text(f"obj-m := {name}.o\n{name}-y := probe.o\n"
                                   f"CFLAGS_probe.o += -DIDAX_OWNERSHIP -DIDAX_LARGE_RING{flags}\n")
    subprocess.run(["make", "-s", "-j4", "-C", BUILD / "vendor/linux", f"O={GUEST}",
                    f"M={dest}", "modules"], check=True)


def lifecycle():
    large_probe("lifecycle")


def file_rq():
    large_probe("file_rq", " -DIDAX_FILE_RQ")


def writers():
    large_probe("writers", " -DIDAX_WRITERS")


def branches():
    large_probe("branches", " -DIDAX_WRITERS -DIDAX_BRANCHES")


def vmm_inputs():
    files = [Path(__file__).resolve(), HERE / "next_discard.rs", HERE / "next_memory.patch",
             HERE / "build_hf_zero.py", *(ROOT / name for name in build_hf_zero.FILES),
             *(p for p in (ROOT / "src/firecracker").rglob("*") if p.is_file()),
             build_hf_zero.BASE / build_hf_zero.PATCH,
             ROOT / "vendor/firecracker" / SECCOMP,
             *(ROOT / "vendor/firecracker/src/vmm/src" / p for p in RUST_FILES)]
    return {str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest() for p in files}


def prepare_vmm(work, env):
    # The on-disk vendor tree can predate the private-file ZERO fix. Regenerate
    # the integrated hooks first, without ever editing the installed baseline.
    tree, _ = build_hf_zero.generate(work, env)
    shutil.copy2(HERE / "next_discard.rs", tree / "src/vmm/src/devices")
    subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", HERE / "next_memory.patch"],
                   cwd=tree, check=True)
    return tree


def cargo(*args):
    env = dict(os.environ, CARGO_TARGET_DIR=str(BUILD / "firecracker-target"),
               CFLAGS_x86_64_unknown_linux_musl="-I" + str(ROOT / "build/integrated/musl-include"))
    with TemporaryDirectory(dir=BUILD) as tmp:
        tree = prepare_vmm(Path(tmp), env)
        subprocess.run(["cargo", *args], cwd=tree, env=env, check=True)


def firecracker():
    inputs = vmm_inputs()
    cargo("build", "--offline", "--release", "--locked", "--target", TARGET, "-p", "firecracker")
    if inputs != vmm_inputs():
        raise ValueError("VMM inputs changed during build")
    (BUILD / "vmm-inputs.json").write_text(json.dumps(inputs, sort_keys=True))


def check_vmm():
    cargo("test", "--offline", "--locked", "--target", TARGET, "-p", "vmm",
          "--lib", "--", "held_", "test_discarded", "test_dirty_memory_ranges")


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
                    optimization_inputs={**build.inputs(), **vmm_inputs()})
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        stage.rename(BUILD / "integrated")
    print(manifest.load_manifest(BUILD / "integrated/build-manifest.json", "integrated", verify=True)["build_id"])


if __name__ == "__main__":
    steps = {f.__name__: f for f in (kernel, probes, firecracker, check_vmm, install)}
    parser = argparse.ArgumentParser()
    parser.add_argument("parts", nargs="*")
    BUILD.mkdir(exist_ok=True)
    parts = parser.parse_args().parts or tuple(steps)
    steps["ownership"] = ownership
    steps["lifecycle"] = lifecycle
    steps["file_rq"] = file_rq
    steps["writers"] = writers
    steps["branches"] = branches
    for part in parts:
        steps[part]()
