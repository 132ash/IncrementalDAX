#!/usr/bin/env python3
"""Prepare independent trees from the pinned public archives and local project sources."""
import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
LOCK = json.loads((ROOT / "config/sources.lock.json").read_text())
FLAVORS = ("upstream", "integrated")


def file_sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def verify_input(path, spec):
    if not path.is_file() or path.is_symlink() or (
            "size" in spec and path.stat().st_size != spec["size"]):
        raise ValueError(f"Invalid or incomplete input: {path}")
    if file_sha256(path) != spec["sha256"]:
        raise ValueError(f"SHA-256 mismatch for locked input: {path}")


def acquire(spec, regctl=None):
    """Use a supplied offline input directory strictly, or fetch missing public inputs."""
    cache = Path(os.environ.get("IDAX_INPUTS", ROOT / "build/inputs")).resolve()
    target = cache / spec["file"]
    if target.exists():
        verify_input(target, spec)
    else:
        if "IDAX_INPUTS" in os.environ:
            raise FileNotFoundError(f"Missing locked input: {target}")
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as staging:
            temp = Path(staging) / target.name
            if "image" in spec:
                command = [regctl, "image", "get-file", spec["image"], "/tools.ext4", temp]
            else:
                command = ["curl", "-fsSL", "--retry", "2", "--connect-timeout", "20",
                           "--proto", "=https", spec["url"], "-o", temp]
            subprocess.run(command, check=True)
            verify_input(temp, spec)
            temp.replace(target)
    return target


def git(tree, *args, input=None):
    # A caller's GIT_INDEX_FILE or alternate object store belongs to the outer checkout.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.check_output(["git", "-C", tree, *args], env=env,
                                   text=True, input=input).rstrip("\n")


def validate_source(tree, spec, *, clean=False):
    marker = tree / ".git/source.json"
    if (tree.is_symlink() or (tree / ".git").is_symlink() or not marker.is_file()
            or (tree / ".git/objects/info/alternates").exists()
            or json.loads(marker.read_text()) != spec):
        raise ValueError(f"Unrecognized source tree {tree}. Move it aside to keep your work before preparing.")
    if clean and (git(tree, "diff", "--name-only", "refs/idax/release", "--") or
                  git(tree, "ls-files", "--others")):
        raise ValueError(f"Unexpected edits in {tree}. Preserve the tree before rebuilding.")


def prepare_source(name, target, storage_patch=False, *, source=None):
    spec = dict(source if source is not None else LOCK[name])
    if storage_patch:
        spec["patch"] = LOCK["storage_patch"]
    if target.exists():
        validate_source(target, spec, clean=name == "agentenv" and not storage_patch)
        return
    archive = acquire(spec)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        with tarfile.open(archive) as source:
            if name != "linux" and source.pax_headers.get("comment") != spec["commit"]:
                raise ValueError(f"Unexpected Git revision in {archive}")
            source.extractall(tmp, filter="data")
        tree, = Path(tmp).iterdir()
        # A private Git index holds originals used by the generators, without shared objects.
        git(tree, "init", "-q")
        if name == "linux":
            for patch in spec["patches"]:
                git(tree, "apply", str(REPO / patch))
            driver = REPO / "idaxfs/linux/idax"
            shutil.copytree(driver, tree / "drivers/block/idax",
                            ignore=shutil.ignore_patterns("*.py", "__pycache__"))
            shutil.copy2(driver / "native_cache.h", tree / "include/linux/idax_native_cache.h")
            shutil.copy2(driver.parent / "host-kvm/idax_hints.h", tree / "arch/x86/kvm/idax_hints.h")
        else:
            if storage_patch:
                git(tree, "apply", str(REPO / spec["patch"]))
            files = git(tree, "ls-files", "--others", "-z")
            git(tree, "update-index", "--add", "-z", "--stdin", input=files)
            git(tree, "update-ref", "refs/idax/release", git(tree, "write-tree"))
        (tree / ".git/source.json").write_text(json.dumps(spec))
        tree.rename(target)


def prepare_assets(flavor):
    output = ROOT / "build" / flavor
    assets = output / "assets"
    agent = ROOT / "vendor" / ("agentenv-upstream" if flavor == "upstream" else "agentenv")
    deps = tomllib.loads((agent / "config/deps_manifest.toml").read_text())
    locked = LOCK["assets"]
    for name, asset in locked.items():
        dep = deps[name].get("kvm", deps[name])
        if asset["version"] != dep["version"]:
            raise ValueError(f"{name} version disagrees with config/deps_manifest.toml")
    installed = output / "build-manifest.json"
    if installed.exists() and (flavor == "upstream" or (output / "tools-source.ext4").is_file()):
        if __package__:
            from .build_manifest import load_manifest
        else:
            from build_manifest import load_manifest
        try:
            load_manifest(installed, flavor, verify=True)
            if flavor == "integrated":
                verify_input(output / "tools-source.ext4", locked["tools"])
        except (ValueError, FileNotFoundError):
            pass
        else:
            return
    regctl = assets / "regctl" / locked["regclient"]["version"] / "regctl"
    regctl.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(acquire(locked["regclient"]), regctl)
    regctl.chmod(0o755)
    overlay = assets / "overlaybd"
    overlay.mkdir(exist_ok=True)
    with tarfile.open(acquire(locked["overlaybd"])) as package:
        package.extractall(overlay, filter="data")
    (overlay / "tools-release.json").write_text(json.dumps({
        "tag_name": locked["overlaybd"]["version"],
        "asset_name": Path(locked["overlaybd"]["url"]).name, "digest": None}))
    tools = acquire(locked["tools"], regctl)
    if flavor == "upstream":
        (output / "kernel").mkdir(exist_ok=True)
        shutil.copyfile(acquire(locked["kernel"]), output / "kernel/vmlinux")
        with tarfile.open(acquire(locked["firecracker"])) as package:
            package.extractall(output / "firecracker-target", filter="data")
        shutil.copyfile(tools, output / "tools.ext4")
    else:
        shutil.copyfile(tools, output / "tools-source.ext4")


def prepare(flavor, tree):
    output = ROOT / "build" / flavor
    (output / "patches").mkdir(parents=True, exist_ok=True)
    if tree in ("agentenv", "all"):
        name = "agentenv-upstream" if flavor == "upstream" else "agentenv"
        prepare_source("agentenv", ROOT / "vendor" / name, storage_patch=flavor == "integrated")
    if flavor == "integrated":
        for component in ("linux", "firecracker"):
            if tree in (component, "all"):
                prepare_source(component, ROOT / "vendor" / component)
    if tree in ("assets", "all"):
        prepare_assets(flavor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree", choices=["linux", "agentenv", "firecracker", "assets", "all"],
                        default="all", nargs="?")
    parser.add_argument("--flavor", choices=[*FLAVORS, "all"], default="integrated")
    args = parser.parse_args()
    if args.flavor == "upstream" and args.tree in ("linux", "firecracker"):
        parser.error("upstream uses the KVM release assets shipped for AgentENV")
    for flavor in FLAVORS if args.flavor == "all" else [args.flavor]:
        prepare(flavor, args.tree)


if __name__ == "__main__":
    main()
