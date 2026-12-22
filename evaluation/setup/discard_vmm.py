"""Build and test the optional DISCARD device in an isolated opt19-next VMM."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import next_build
from .next_build import ROOT, TARGET

BUILD = ROOT / "build/version-reclamation"
SRC = ROOT / "src/firecracker-discard"
PATCH = SRC / "block.patch"
MODULE = SRC / "discard.rs"
DEVICE = "src/vmm/src/devices/virtio/block/virtio"
FLAGS = ["--locked", "--offline", "--target", TARGET, "-j20"]


def inputs():
    tree = ROOT / "vendor/firecracker"
    files = [Path(__file__).resolve(), PATCH, MODULE, ROOT / "scripts/env.sh",
             tree / "Cargo.lock", tree / "Cargo.toml", tree / "src/firecracker/build.rs"]
    files.extend(tree / line[6:] for line in PATCH.read_text().splitlines()
                 if line.startswith("--- a/"))
    return next_build.vmm_inputs() | {
        str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest() for p in files
    }


def build():
    before = inputs()
    BUILD.mkdir(exist_ok=True)
    env = dict(os.environ, CARGO_TARGET_DIR=str(BUILD / "firecracker-target"),
               CFLAGS_x86_64_unknown_linux_musl="-I" + str(ROOT / "build/integrated/musl-include"))
    with TemporaryDirectory(dir=BUILD) as work:
        tree = next_build.prepare_vmm(Path(work), env)
        subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", PATCH],
                       cwd=tree, check=True)
        shutil.copy2(MODULE, tree / DEVICE)
        # Upstream block tests share counters under a single test drive ID.
        result = subprocess.run(
            ["cargo", "test", *FLAGS, "-p", "vmm", "--lib", "--", "--test-threads=1",
             "devices::virtio::block::virtio::", "held_", "test_discarded", "test_dirty_memory_ranges"],
            cwd=tree, env=env, stdout=subprocess.PIPE, text=True)
        print(result.stdout, flush=True)
        result.check_returncode()
        if result.stdout.count("::discard::tests::idax_discard_") < 5:
            raise ValueError("missing virtio DISCARD tests")
        subprocess.run(["cargo", "build", *FLAGS, "--release", "-p", "firecracker"],
                       cwd=tree, env=env, check=True)
    if inputs() != before:
        raise ValueError("VMM inputs changed during build")
    (BUILD / "vmm-inputs.json").write_text(json.dumps(before, sort_keys=True))


if __name__ == "__main__":
    build()
