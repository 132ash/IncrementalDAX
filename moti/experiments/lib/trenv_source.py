"""Explicit, optional TrEnv-X checkout for the historical motivation experiments."""
import json
import os
from pathlib import Path
import subprocess
import sys

REVISION = "53041d8c924514fca27e363cce7f5af8079267ce"


def checkout():
    value = os.getenv("TRENVX_ROOT")
    if not value or not Path(value).is_absolute():
        raise SystemExit("set TRENVX_ROOT to an absolute TrEnv-X checkout at " + REVISION)
    root = Path(value).resolve(strict=True)
    if subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"], text=True).strip() != REVISION:
        raise SystemExit("TrEnv-X checkout must be at " + REVISION)
    return root


def render(template, root):
    return template.read_text().replace('"@ENVD@"', json.dumps(str(root / "packages/envd/bin/envd")))


if __name__ == "__main__":
    root = checkout()
    print(render(Path(sys.argv[1]), root) if len(sys.argv) > 1 else root)
