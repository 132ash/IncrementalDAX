"""Build in a private tree. Keep the attested p16 build and checkout untouched."""

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluation.setup.build_performance import prepare
from IDAX_sandbox.scripts import build_manifest as manifest
from IDAX_sandbox.scripts.prepare import ROOT

BASE = ROOT / "build/p16/integrated"
BUILD = ROOT / "build/opt18"
DRIVER = ROOT.parent / "idaxfs/linux/idax"


def kernel():
    tree, out = BUILD / "vendor/linux", BUILD / "kernel"
    if not tree.exists():
        shutil.copytree(
            ROOT / "vendor/linux", tree, symlinks=True, ignore=shutil.ignore_patterns(".git")
        )
    target = tree / "drivers/block/idax"
    # Use the existing Firecracker adapter, including its platform and drain shim.
    for src in DRIVER.iterdir():
        if src.suffix in (".h", ".inc", ".c"):
            shutil.copy2(src, target / src.name)
    (BUILD / "build/integrated/patches").mkdir(parents=True, exist_ok=True)
    adapter = importlib.util.spec_from_file_location("guest", ROOT / "scripts/apply-guest.py")
    guest = importlib.util.module_from_spec(adapter)
    adapter.loader.exec_module(guest)
    guest.ROOT, guest.TARGET = BUILD, target
    guest.LAST = BUILD / "build/integrated/guest-integration-last"
    if not (BUILD / "src").exists():
        (BUILD / "src").symlink_to(ROOT / "src")
    guest.main()
    out.mkdir(exist_ok=True)
    shutil.copy2(ROOT / "build/integrated/kernel/.config", out / ".config")
    for goal in ("olddefconfig", "vmlinux"):
        subprocess.run(["make", "-s", "-j40", "-C", tree, "O=" + str(out), goal], check=True)
    return out / "vmlinux"


def cargo_env():
    target = BUILD / "cargo"
    if not target.exists():
        shutil.copytree(ROOT / "build/integrated/cargo", target, symlinks=True)
    return dict(os.environ, CARGO_TARGET_DIR=str(target), CARGO_BUILD_JOBS="20")


def helper():
    env = cargo_env()
    args = ["--release", "--offline", "--locked", "--manifest-path", ROOT / "src/guest-helper/Cargo.toml"]
    subprocess.run(["cargo", "build", "--target", "x86_64-unknown-linux-musl", *args], env=env, check=True)
    subprocess.run(["cargo", "test", *args], env=env, check=True)
    shutil.copy2(ROOT / "build/integrated/tools-source.ext4", BUILD / "tools-source.ext4")
    # Use the same build-tools script and upstream image in a separate build root.
    script = ROOT / "scripts/build-tools.sh"
    text = script.read_text().replace('source "$(dirname "$0")/env.sh"', 'source "$IDAX_SANDBOX_ROOT/scripts/env.sh"\nexport IDAX_BUILD_ROOT="$IDAX_SANDBOX_ROOT/build/opt18"')
    tool = BUILD / "build-tools.sh"
    tool.write_text(text)
    subprocess.run(["bash", tool], env=env, check=True)
    manifest.check_tools(BUILD / "tools.ext4", "integrated", json.loads((BASE / "build-manifest.json").read_bytes())["envd_version"])


def server():
    from IDAX_sandbox.scripts import ram_publish

    env = cargo_env()
    with TemporaryDirectory(dir=BUILD) as tmp:
        tree = Path(tmp) / "agentenv"
        prepare(tree)
        ram_publish.prepare(tree)
        args = ["--release", "--locked", "--offline", "-p", "agentenv"]
        subprocess.run(["cargo", "build", *args, "--bin", "server"], env=env, cwd=tree, check=True)
        for name in ("sandbox::firecracker::broker::tests", "ram_publish", "posixfs::artifacts::tests",
                     "sandbox::firecracker::overlaybd_snapshot::tests"):
            subprocess.run(["cargo", "test", *args, "--lib", name], env=env, cwd=tree, check=True)


def install():
    parent = manifest.load_manifest(BASE / "build-manifest.json", "integrated", verify=True)
    sources = [
        Path(__file__).resolve(), ROOT / "scripts/apply-guest.py", ROOT / "scripts/build-tools.sh",
        ROOT / "scripts/ram_pack.py", ROOT / "scripts/ram_publish.py", ROOT / "src/storage/ram_pack.rs",
        ROOT / "src/guest-platform.inc", ROOT / "src/guest/native_drain.inc",
        ROOT.parent / "evaluation/setup/build_performance.py",
        ROOT.parent / "evaluation/setup/hf_handoff.patch",
        *(ROOT / "src/agentenv").glob("*.rs"), *(ROOT / "src/guest-helper/src").glob("*.rs"),
        *(p for p in DRIVER.iterdir() if p.suffix in (".inc", ".h", ".c")),
    ]
    with TemporaryDirectory(dir=BUILD) as tmp:
        stage = Path(tmp) / "integrated"
        shutil.copytree(BASE, stage, symlinks=True)
        for path in ["kernel/vmlinux", "cargo/release/server", "tools.ext4"]:
            shutil.copy2(BUILD / path, stage / path)
        records = manifest.artifacts(stage, "integrated")
        info = dict(
            parent, parent_build_id=parent["build_id"], artifacts=records,
            elf_ids=manifest.elf_ids(stage, records),
            optimization_inputs={str(p.relative_to(ROOT.parent)): sha256(p.read_bytes()).hexdigest()
                                 for p in sources},
        )
        info["build_id"] = manifest.build_identity(info)
        (stage / "build-manifest.json").write_text(json.dumps(info, indent=2) + "\n")
        stage.rename(BUILD / "integrated")
    print(manifest.load_manifest(BUILD / "integrated/build-manifest.json", "integrated", verify=True)["build_id"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    steps = {f.__name__: f for f in (kernel, helper, server, install)}
    parser.add_argument("parts", nargs="*", help="ordered subset of " + ", ".join(steps))
    BUILD.mkdir(exist_ok=True)
    for part in parser.parse_args().parts or steps:
        steps[part]()
