#!/usr/bin/env python3
"""Validate published paths, local documentation links and experiment routing."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import unquote, urlsplit

from check_git_contents import excluded


ROOT = Path(__file__).resolve().parents[2]
SUBMODULES = ("baselines/AgentENV", "baselines/TrEnv-X")
ROUTES = (
    ("agentenv", "prettier-14400", "run cleanup enable-direct-io disable-direct-io"),
    ("trenvx", "prettier-14400", "run setup build-kernel"),
    ("agentenv-page-cache", "prettier-6604", "run cleanup"),
    ("agentenv-drop-cache", "prettier-6604", "run cleanup"),
    ("trenvx", "prettier-6604", "run setup build-kernel"),
    ("agentenv", "prettier-6604-rl-fork", "grpo bpo tvcache cleanup"),
    ("trenvx", "prettier-6604-rl-fork", "grpo bpo tvcache setup build-kernel"),
)


def published_files(root=ROOT):
    paths = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    ).decode().split("\0")
    return sorted({p for p in paths if p and not excluded(p) and (root / p).is_file()})


def main():
    files = published_files()
    present = set(files)
    errors = []
    counts = {"files": len(files), "markdown_links": 0, "python": 0, "shell": 0, "routes": 0}
    for required in ("README.md", "idaxfs/README.md", "moti/README.md", "baselines/README.md",
                     "docs/README.md", "docs/design/README.md", "docs/implementation/README.md", ".gitmodules"):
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
        content = re.sub(r"^```.*?^```[^\n]*", "", path.read_text(), flags=re.M | re.S)
        for raw in re.findall(r"\[[^\]\n]*\]\(([^)\n]+)\)", content):
            target = raw.strip().split(' "', 1)[0].strip("<>")
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            counts["markdown_links"] += 1
            resolved = (path.parent / unquote(parsed.path)).resolve()
            try:
                relative = resolved.relative_to(ROOT).as_posix()
            except ValueError:
                errors.append(f"{name}: link outside repository: {target}")
                continue
            in_submodule = any(relative == s or relative.startswith(s + "/") for s in SUBMODULES)
            if not in_submodule and relative not in present and not any(p.startswith(relative + "/") for p in present):
                errors.append(f"{name}: unpublished or missing link: {target}")
    for path in sorted((ROOT / "idaxfs/performance/fixtures/rl-rollout").glob("*.json")):
        source = json.loads(path.read_text())["source"]
        if Path(source).is_absolute() or source + "/task.json" not in present:
            errors.append(f"{path.relative_to(ROOT)}: invalid workload source: {source}")
    # --dry-run returns the selected script without invoking a service or VM.
    with tempfile.TemporaryDirectory(prefix="idax layout ") as other_cwd:
        for system, workload, actions in ROUTES:
            for action in actions.split():
                result = subprocess.run(
                    ["bash", str(ROOT / "moti/experiments/run.sh"), "--dry-run", system, workload, action],
                    cwd=other_cwd, capture_output=True, text=True,
                )
                target = Path(result.stdout.strip())
                counts["routes"] += 1
                if result.returncode or not target.is_file() or not os.access(target, os.X_OK):
                    errors.append(f"route {system}/{workload}/{action}: {result.stderr.strip()}")
    print(json.dumps({**counts, "errors": errors}, indent=2, ensure_ascii=False))
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
