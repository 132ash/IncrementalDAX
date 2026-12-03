#!/usr/bin/env python3
"""Check published Git trees and history without reading experiment payloads."""
import argparse
import json
from pathlib import Path
import subprocess


PREFIX = "incremental-dax/"
MAX_BLOB = 1024 * 1024
SUMMARIES = {
    "README.md", "summary.csv", "coverage.csv", "contract.json",
    "comparison.png", "comparison.svg", "mechanisms/README.md",
}
GENERATED = (
    "build/", "target/", "runtime/", "results/", "improvement/",
    "linux/vendor/", "toolchains/rust/",
)
SUFFIXES = (
    ".log", ".pstats", ".pyc", ".pyo", ".ext4", ".qcow2", ".raw",
    ".img", ".data", ".prepared", ".tar", ".tgz", ".zip", ".o", ".ko",
)


def excluded(path):
    """Return the publication exclusion reason for an IDAX repository path."""
    if not path.startswith(PREFIX):
        return None
    rel = path[len(PREFIX):]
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rev", default="HEAD")
    parser.add_argument("--all-history", action="store_true")
    args = parser.parse_args()
    rev = git("rev-parse", "--verify", args.rev + "^{commit}").decode().strip()
    commits = git("rev-list", rev).decode().splitlines() if args.all_history else [rev]
    blobs = {}
    failures = set()
    for commit in commits:
        for row in git("ls-tree", "-r", "-z", commit, "--", PREFIX).split(b"\0"):
            if not row:
                continue
            metadata, raw_path = row.split(b"\t", 1)
            _, kind, oid = metadata.decode().split()
            path = raw_path.decode()
            reason = excluded(path)
            if reason:
                failures.add((path, reason))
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
            if int(value) > MAX_BLOB:
                failures.update((path, "blob exceeds 1 MiB") for path in blobs[oid])
    print(json.dumps({
        "revision": rev, "commits_checked": len(commits),
        "unique_blobs": len(blobs), "unique_blob_bytes": sum(sizes.values()),
        "largest_blob_bytes": max(sizes.values(), default=0),
        "violations": len(failures),
        "first_violations": [dict(path=p, reason=r) for p, r in sorted(failures)[:20]],
    }, indent=2))
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
