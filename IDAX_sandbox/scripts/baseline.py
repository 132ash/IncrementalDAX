#!/usr/bin/env python3
"""Record the actual local trees and capabilities; never reset their edits."""
import json
import os
from pathlib import Path
import platform
import subprocess

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent


def command(*args):
    result = subprocess.run(args, text=True, capture_output=True)
    return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}


def main():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    output = ROOT / "results" / "baseline.json"
    if output.exists():
        raise SystemExit(f"Refusing to overwrite initial baseline: {output}")
    trees = {}
    for name, path in {
        "repository": REPO,
        "agentenv": REPO / "baselines/AgentENV",
        "linux": REPO / "idaxfs/linux/vendor/linux",
        "firecracker": ROOT / "vendor/firecracker",
    }.items():
        trees[name] = {"path": str(path),
                       "commit": command("git", "-C", str(path), "rev-parse", "HEAD"),
                       "status": command("git", "-C", str(path), "status", "--short")}
    result = {
        "recorded_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
        "host": platform.uname()._asdict(), "trees": trees,
        "devices": {p: os.access(p, os.R_OK | os.W_OK)
                    for p in ("/dev/kvm", "/dev/ublk-control")},
        "ksm_run": Path("/sys/kernel/mm/ksm/run").read_text().strip(),
        "nested": Path("/sys/module/kvm_intel/parameters/nested").read_text().strip(),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + "\n")
    print(output)


if __name__ == "__main__":
    main()
