"""Build one opt19-next VMM for the required and disabled KVM source policies."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import next_build
from .next_build import ROOT, TARGET, manifest
from evaluation.workloads.runner.backends import HOST_BUILD

BUILD = ROOT / "build" / HOST_BUILD
PATCH = ROOT / "src/firecracker-host/source.patch"


def inputs():
    return next_build.vmm_inputs() | {
        str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest()
        for p in (PATCH, Path(__file__).resolve(), ROOT / "scripts/env.sh",
                  ROOT / "vendor/firecracker/Cargo.lock", ROOT / "vendor/firecracker/Cargo.toml")
    }


def build():
    base = next_build.BUILD / "integrated"
    parent = manifest.load_manifest(base / "build-manifest.json", "integrated", verify=True)
    before = inputs()
    BUILD.mkdir(exist_ok=True)
    if (BUILD / "integrated").exists():
        raise FileExistsError("keep existing host experiment install")
    with TemporaryDirectory(dir=BUILD) as tmp:
        work = Path(tmp)
        cache = work / "firecracker-target"
        shutil.copytree(ROOT / "build/integrated/firecracker-target", cache, symlinks=True)
        env = dict(os.environ, CARGO_TARGET_DIR=str(cache),
                   CFLAGS_x86_64_unknown_linux_musl="-I" + str(ROOT / "build/integrated/musl-include"))
        tree = next_build.prepare_vmm(work, env)
        subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", PATCH],
                       cwd=tree, check=True)
        flags = ["--locked", "--offline", "--target", TARGET, "-j20"]
        result = subprocess.run(["cargo", "test", *flags, "-p", "vmm", "--lib", "--",
                                 "host_source_policy", "held_", "test_discarded", "test_dirty_memory_ranges"],
                                cwd=tree, env=env, check=True, text=True, stdout=subprocess.PIPE)
        print(result.stdout, flush=True)
        if "host_source_policy ... ok" not in result.stdout:
            raise ValueError("missing policy test")
        subprocess.run(["cargo", "build", *flags, "--release", "-p", "firecracker"],
                       cwd=tree, env=env, check=True)
        stage = work / "integrated"
        shutil.copytree(base, stage, symlinks=True)
        binary = parent["artifacts"]["firecracker"]["path"]
        shutil.copy2(work / binary, stage / binary)
        records = manifest.artifacts(stage, "integrated")
        changed = {k for k, v in records.items() if v["sha256"] != parent["artifacts"][k]["sha256"]}
        if changed != {"firecracker"} or before != inputs():
            raise ValueError("unexpected artifacts or stale VMM inputs")
        data = dict(parent, parent_build_id=parent["build_id"], artifacts=records,
                    optimization_inputs=before, elf_ids=manifest.elf_ids(stage, records),
                    host_source_policy=1)
        data["build_id"] = manifest.build_identity(data)
        (stage / "build-manifest.json").write_text(json.dumps(data, indent=2) + "\n")
        manifest.load_manifest(stage / "build-manifest.json", "integrated", verify=True)
        stage.rename(BUILD / "integrated")
        print(data["build_id"])


if __name__ == "__main__":
    build()
