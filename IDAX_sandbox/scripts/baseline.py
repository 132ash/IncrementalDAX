#!/usr/bin/env python3
"""Record the selected builds and local host capabilities without touching old reports."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform

from build_manifest import FLAVORS, ROOT, load_manifest


def read_capability(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return "unknown"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flavor", choices=[*FLAVORS, "all"], default="all")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    flavors = FLAVORS if args.flavor == "all" else [args.flavor]
    manifests = {f: load_manifest(ROOT / "build" / f / "build-manifest.json", f) for f in flavors}
    result = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "host": platform.uname()._asdict(),
        "builds": manifests,
        "devices": {p: os.access(p, os.R_OK | os.W_OK) for p in ("/dev/kvm", "/dev/ublk-control")},
        "ksm_run": read_capability("/sys/kernel/mm/ksm/run"),
        "nested": read_capability("/sys/module/kvm_intel/parameters/nested"),
    }
    output = args.output or ROOT / "build" / ("baseline-" + args.flavor + ".json")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")
    print(output)


if __name__ == "__main__":
    main()
