#!/usr/bin/env python3
"""Check published Git trees and history without reading experiment payloads."""
import argparse
import json
from pathlib import Path
import subprocess


PREFIX = "idaxfs/"
MAX_BLOB = 1024 * 1024
SUMMARIES = {
    "README.md", "summary.csv", "coverage.csv", "contract.json",
    "comparison.png", "comparison.svg", "mechanisms/README.md",
}
MOTI_FIGURES = {
    "moti/results/exp1-single-app-smoke/agentenv/figures/latency-by-action.svg",
    "moti/results/exp1-single-app-smoke/agentenv/figures/memory-breakdown.svg",
}
GENERATED = (
    "build/", "target/", "runtime/", "results/", "improvement/",
    "linux/vendor/", "vendor/", "toolchains/rust/",
)
SUFFIXES = (
    ".log", ".pstats", ".pyc", ".pyo", ".ext4", ".qcow2", ".raw",
    ".img", ".data", ".prepared", ".tar", ".tgz", ".zip", ".o", ".ko",
)


def excluded(path):
    """Return the publication exclusion reason for a project repository path."""
    parts = path.split("/")
    if any(p in {".aws", ".agents", ".codex", ".artifacts", ".cache", "__pycache__", "raw", "diagnostics"} for p in parts):
        return "local configuration or raw measurement"
    if parts[-1] == "deepseekAPI" or parts[-1] == ".env" or parts[-1].startswith(".env."):
        return "local credential configuration"
    if path.endswith((".pptx", ".pdf", ".pem", ".key")):
        return "local document export or credential"
    if path.startswith("moti/results/") and not path.endswith(".md") and path not in MOTI_FIGURES:
        return "detailed motivation measurement"
    if path.startswith(("incremental-dax/", "motivation/")):
        return "obsolete repository layout"
    if path.startswith("evaluation/"):
        if any(p in {"runs", "build", "target", "vendor", "runtime", "results"} for p in parts[1:-1]):
            return "generated evaluation tree"
        if (path.endswith(SUFFIXES + (".bin", ".elf", ".a", ".so")) or ".tar." in path or
                ".so." in parts[-1] or parts[-1] in {"vmlinux", "bzImage", "disk-guard.jsonl", "credentials"}):
            return "evaluation binary artifact, credential or diagnostic log"
        return None
    if path.startswith("IDAX_sandbox/"):
        rel = path[len("IDAX_sandbox/"):]
        if any(part in {"build", "target", "vendor", "runtime"} for part in parts[1:-1]):
            return "generated sandbox tree"
        if "runs" in parts[1:-1]:
            return "raw sandbox experiment"
        if rel.endswith(SUFFIXES + (".bin", ".elf", ".a", ".so")) or ".tar." in rel or ".so." in parts[-1]:
            return "sandbox binary artifact, archive or diagnostic log"
        if parts[-1] in {"vmlinux", "bzImage"}:
            return "sandbox kernel binary"
        return None
    if not path.startswith(PREFIX):
        return None
    rel = path[len(PREFIX):]
    # Versioned execution plans and their review reports are documentation.
    # Raw measurements and build artifacts under improvement remain excluded.
    if rel.startswith(('improvement/IDAX-next/', 'improvement/round3/')) and rel.endswith('.md') and rel.count('/') == 2:
        return None
    if rel.startswith(GENERATED):
        return "generated output or historical experiment"
    if "__pycache__" in rel.split("/") or rel.endswith(SUFFIXES) or ".tar." in rel:
        return "binary artifact, archive or diagnostic log"
    if rel.startswith("performance/data/"):
        if rel[len("performance/data/"):] not in SUMMARIES:
            return "detailed experiment data"
    elif rel.startswith("performance/"):
        child = rel[len("performance/"):].split("/", 1)
        if len(child) > 1 and child[0] not in {"scripts", "fixtures"}:
            return "historical performance stage"
    return None


def git(*args):
    root = Path(__file__).resolve().parents[2]
    return subprocess.check_output(["git", "-C", str(root), *args])


def check_delivery_path(path, gitlink, failures):
    if gitlink:
        failures.add((path, "gitlink in delivery tree"))
    if path in (".gitmodules", "baselines") or path.startswith("baselines/"):
        failures.add((path, "obsolete baseline registration or checkout"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rev", default="HEAD")
    parser.add_argument("--all-history", action="store_true")
    parser.add_argument("--index", action="store_true", help="check the staged tree before creating a commit")
    args = parser.parse_args()
    if args.index and (args.all_history or args.rev != "HEAD"):
        parser.error("--index cannot be combined with --all-history or --rev")
    rev = git("rev-parse", "--verify", args.rev + "^{commit}").decode().strip()
    commits = [] if args.index else git("rev-list", rev).decode().splitlines() if args.all_history else [rev]
    blobs = {}
    failures = set()
    if args.index:
        for row in git("ls-files", "--stage", "-z").split(b"\0"):
            if not row:
                continue
            metadata, raw_path = row.split(b"\t", 1)
            mode, oid, stage = metadata.decode().split()
            path = raw_path.decode()
            reason = excluded(path)
            if reason:
                failures.add((path, reason))
            check_delivery_path(path, mode == "160000", failures)
            if stage != "0":
                failures.add((path, "unresolved merge stage"))
            if mode != "160000":
                blobs.setdefault(oid, set()).add(path)
    for commit in commits:
        for row in git("ls-tree", "-r", "-z", commit).split(b"\0"):
            if not row:
                continue
            metadata, raw_path = row.split(b"\t", 1)
            _, kind, oid = metadata.decode().split()
            path = raw_path.decode()
            reason = excluded(path)
            if reason:
                failures.add((path, reason))
            if not args.all_history:
                check_delivery_path(path, kind == "commit", failures)
            if kind == "blob":
                blobs.setdefault(oid, set()).add(path)
    sizes = {}
    if blobs:
        result = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parents[2]), "cat-file",
             "--batch-check=%(objectname) %(objectsize)"],
            input="\n".join(blobs) + "\n", text=True, capture_output=True, check=True,
        )
        for row in result.stdout.splitlines():
            oid, value = row.split()
            sizes[oid] = int(value)
            if int(value) >= MAX_BLOB:
                failures.update((path, "blob must be smaller than 1 MiB") for path in blobs[oid])
    print(json.dumps({
        "revision": rev, "commits_checked": len(commits),
        "index_checked": args.index,
        "unique_blobs": len(blobs), "unique_blob_bytes": sum(sizes.values()),
        "largest_blob_bytes": max(sizes.values(), default=0),
        "violations": len(failures),
        "first_violations": [dict(path=p, reason=r) for p, r in sorted(failures)[:20]],
    }, indent=2))
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
