"""Local HTTP client on the verified combined installation."""
import os
from pathlib import Path
import shutil
import subprocess

from IDAX_sandbox.scripts.prepare import LOCK, validate_source
from . import combined_build, sparse_build, standard_build
from .next_build import ROOT, manifest

NAME = "standard-kvm-local"
PATCH = ROOT / "src/agentenv-standard/local.patch"
TREE = ROOT / "vendor/agentenv"


def sources():
    _, report, inputs, flags, chain = combined_build.sources()
    path, parent = combined_build.installed(report, inputs, flags, {"firecracker"})
    validate_source(TREE, dict(LOCK["agentenv"], patch=LOCK["storage_patch"]))
    files = [Path(__file__).resolve(), PATCH, *(p for p in TREE.rglob("*")
             if p.is_file() and not {".git", "target"}.intersection(p.parts))]
    extra = {str(p.relative_to(ROOT.parent)): manifest.file_sha256(p) for p in sorted(files)}
    metadata = dict(flags, build=NAME, local=True, combined_build_id=parent["build_id"])
    return path, parent, inputs | extra, metadata, (report, *chain)


def client(work, _parent):
    tree, cache = work / "agentenv", work / "cargo"
    shutil.copytree(TREE, tree, symlinks=True, ignore=shutil.ignore_patterns(".git", "target"))
    standard_build.apply(tree, PATCH)
    shutil.copytree(ROOT / "build/integrated/cargo", cache, symlinks=True)
    env = dict(os.environ, CARGO_TARGET_DIR=str(cache), CARGO_BUILD_JOBS="16")
    args = ["--release", "--locked", "--offline", "-p", "aenv", "--bin", "aenv"]
    result = subprocess.run(["cargo", "test", *args, "--", "grpc::", "client::files::"],
                            cwd=tree, env=env, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    result.check_returncode()
    if "only_loopback_http ... ok" not in result.stdout:
        raise ValueError("missing loopback test")
    subprocess.run(["cargo", "build", *args], cwd=tree, env=env, check=True)


if __name__ == "__main__":
    sparse_build.install(NAME, sources, client, {"aenv"})
