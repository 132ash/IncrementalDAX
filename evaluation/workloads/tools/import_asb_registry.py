#!/usr/bin/env python3
"""Populate an empty workspace from the canonical task contracts without overriding local edits."""
from __future__ import annotations

from common import REPO, ROOT, refresh_registry, write_bytes, write_json


def import_registry(root=ROOT, repo=REPO):
    for path in sorted((repo / "evaluation/workloads/tasks").glob("*/manifest.json")):
        source = path.parent
        target = root / "tasks" / source.name
        files = [*source.glob("*.json"), *source.glob("*.py"), *source.glob("compat/*.json")]
        for item in files:
            destination = target / item.relative_to(source)
            if item.name != "provenance.json" and not destination.exists():
                write_bytes(destination, item.read_bytes())
        if not (target / "provenance.json").exists():
            write_json(target / "provenance.json", dict(schema_version="1.0", task_id=source.name,
                                                        trajectories=[], fetch_attempts=[]))
    refresh_registry(root)


if __name__ == "__main__":
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    import_registry(parser.parse_args().root)
