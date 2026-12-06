#!/usr/bin/env python3
"""Create isolated source trees from the current IDAX/AgentENV worktrees."""
import argparse
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
FIRECRACKER_REV = "90288c397d6d3fa576f9d367d997bdeebf835f10"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def clone_worktree(source, target):
    if target.exists():
        print(f"Using existing {target}; not resetting local edits", flush=True)
        return
    run("git", "clone", "--shared", "--no-hardlinks", str(source), str(target))
    changes = subprocess.check_output(["git", "-C", str(source), "diff", "HEAD", "--binary"])
    if changes:
        run("git", "-C", str(target), "apply", "-", input=changes)
    untracked = subprocess.check_output([
        "git", "-C", str(source), "ls-files", "--others", "--exclude-standard", "-z"])
    for raw in untracked.split(b"\0"):
        if not raw:
            continue
        name = raw.decode()
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / name, destination)


def install_native_input(tree):
    """Replay the native storage input on a clean submodule checkout.

    The original checkout remains untouched. A current local worktree may
    already contain the complete patch; unrelated edits are never reset.
    """
    patch = ROOT / "patches/agentenv-native-input.patch"
    check = ["git", "-C", str(tree), "apply", "--check"]
    if subprocess.run([*check, "--reverse", str(patch)], capture_output=True).returncode == 0:
        return
    if subprocess.run([*check, str(patch)], capture_output=True).returncode:
        raise SystemExit("Native input differs from the recorded patch; preserve and review " + str(tree))
    run("git", "-C", str(tree), "apply", str(patch))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree", choices=["linux", "agentenv", "firecracker", "all"], default="all", nargs="?")
    args = parser.parse_args()
    (ROOT / "vendor").mkdir(exist_ok=True)
    if args.tree in ("linux", "all"):
        tree = ROOT / "vendor/linux"
        fresh = not tree.exists()
        clone_worktree(REPO / "idaxfs/linux/vendor/linux", tree)
        # Source-of-truth is the current driver, including Round 3/4 changes.
        if fresh:
            shutil.copytree(REPO / "idaxfs/linux/idax", tree / "drivers/block/idax",
                            dirs_exist_ok=True, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
            shutil.copy2(REPO / "idaxfs/linux/idax/native_cache.h", tree / "include/linux/idax_native_cache.h")
            shutil.copy2(REPO / "idaxfs/linux/host-kvm/idax_hints.h", tree / "arch/x86/kvm/idax_hints.h")
    if args.tree in ("agentenv", "all"):
        tree = ROOT / "vendor/agentenv"
        clone_worktree(REPO / "baselines/AgentENV", tree)
        install_native_input(tree)
    if args.tree in ("firecracker", "all"):
        tree = ROOT / "vendor/firecracker"
        if not tree.exists():
            run("git", "clone", "--no-checkout", "https://github.com/kvcache-ai/firecracker.git", str(tree))
            run("git", "-C", str(tree), "checkout", "--detach", FIRECRACKER_REV)
        head = subprocess.check_output(["git", "-C", str(tree), "rev-parse", "HEAD"], text=True).strip()
        if head != FIRECRACKER_REV:
            raise SystemExit(f"Expected Firecracker {FIRECRACKER_REV}, found {head}; tree left unchanged")


if __name__ == "__main__":
    main()
