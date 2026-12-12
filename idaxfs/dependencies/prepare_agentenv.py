#!/usr/bin/env python3
"""Install only the IDAX storage patch on the same release as the sandbox."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
from IDAX_sandbox.scripts.prepare import LOCK, prepare_source, validate_source


def main():
    tree = ROOT / "vendor/agentenv"
    prepare_source("agentenv", tree, storage_patch=True)
    validate_source(tree, dict(LOCK["agentenv"], patch=LOCK["storage_patch"]), clean=True)
    print(tree)


if __name__ == "__main__":
    main()
