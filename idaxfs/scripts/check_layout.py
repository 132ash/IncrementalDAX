#!/usr/bin/env python3
"""Validate published paths, immutable plans, documentation and experiment routing."""
from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import unquote, urlsplit

from check_git_contents import excluded


ROOT = Path(__file__).resolve().parents[2]


def published_files(root=ROOT, *, include_untracked=False):
    command = ["git", "-C", str(root), "ls-files", "-z", "--cached"]
    if include_untracked:
        command.extend(["--others", "--exclude-standard"])
    paths = subprocess.check_output(command).decode().split("\0")
    return sorted({p for p in paths if p and not excluded(p) and (root / p).is_file()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-untracked", action="store_true", help="also inspect local drafts and new files")
    args = parser.parse_args()
    files = published_files(include_untracked=args.include_untracked)
    present = set(files)
    errors = []
    counts = {"files": len(files), "markdown_links": 0, "python": 0, "shell": 0, "routes": 0}
    plans = json.loads((ROOT / "improvements/plan_paths.json").read_text())
    for name, digest in plans.items():
        if name not in present or sha256((ROOT / name).read_bytes()).hexdigest() != digest:
            errors.append(f"missing or changed execution plan: {name}")
    counts.update(locked_plans=len(plans), retired_plan_references=0)
    # Only plans protected above can cite files from the last pre-cleanup revision.
    retired = set(subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-tree", "-rz", "--name-only", "30a65353", "--", "evaluation/"]
    ).decode().split("\0"))
    for required in ("README.md", "idaxfs/README.md", "IDAX_sandbox/config/sources.lock.json",
                     "docs/README.md", "docs/interfaces.md", "evaluation/run.sh",
                     "evaluation/test1-e2e/run.sh", "evaluation/workloads/runner/events.py"):
        if required not in present:
            errors.append(f"missing published file: {required}")
    for name in files:
        path = ROOT / name
        if path.suffix == ".py":
            counts["python"] += 1
            try:
                compile(path.read_bytes(), name, "exec")
            except (SyntaxError, ValueError) as error:
                errors.append(f"{name}: {error}")
        elif path.suffix == ".sh":
            counts["shell"] += 1
            result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
            if result.returncode:
                errors.append(result.stderr.strip())
        if path.suffix != ".md":
            continue
        # Inline links in prose; code examples can contain literal Markdown syntax.
        content = re.sub(r"^(```|~~~).*?^\1[^\n]*", "", path.read_text(), flags=re.M | re.S)
        parent = path.parent
        for raw in re.findall(r"\[[^\]\n]*\]\(([^)\n]+)\)", content):
            target = raw.strip().split(' "', 1)[0].strip("<>")
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            counts["markdown_links"] += 1
            resolved = (parent / unquote(parsed.path)).resolve()
            try:
                relative = resolved.relative_to(ROOT).as_posix()
            except ValueError:
                errors.append(f"{name}: link outside repository: {target}")
                continue
            if name in plans and relative not in present and relative in retired:
                counts["retired_plan_references"] += 1
                continue
            if relative not in present and not any(p.startswith(relative + "/") for p in present):
                errors.append(f"{name}: unpublished or missing link: {target}")
    with tempfile.TemporaryDirectory(prefix="idax layout ") as other_cwd:
        runner = ROOT / "evaluation/run.sh"
        if not os.access(runner, os.X_OK):
            errors.append("evaluation/run.sh is not executable")
        else:
            result = subprocess.run([runner, "check"], cwd=other_cwd, capture_output=True, text=True)
            if result.returncode:
                errors.append(f"current workload check: {result.stderr.strip()}")
            counts["routes"] += 1
    print(json.dumps({**counts, "errors": errors}, indent=2, ensure_ascii=False))
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
