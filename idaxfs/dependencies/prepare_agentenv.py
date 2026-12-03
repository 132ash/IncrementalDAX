#!/usr/bin/env python3
"""Apply the published IDAX storage changes to the pinned AgentENV checkout."""
from pathlib import Path
import subprocess


BASE = "6c67f92afb8e697bd4d5eb1715864119c1e10c5d"


def main():
    here = Path(__file__).resolve().parent
    checkout = here.parents[1] / "baselines" / "AgentENV"
    patch = here / "agentenv.patch"
    if not (checkout / "Cargo.toml").is_file():
        raise SystemExit("Run: git submodule update --init baselines/AgentENV")
    prefix = ["git", "-C", str(checkout), "apply"]
    applied = subprocess.run(prefix + ["--reverse", "--check", str(patch)],
                             capture_output=True).returncode == 0
    if applied:
        print("IDAX AgentENV storage patch is already applied.")
        return
    head = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                   text=True).strip()
    if head != BASE:
        raise SystemExit(f"Use a checkout at {BASE}; the existing checkout was left unchanged.")
    subprocess.run(prefix + ["--check", str(patch)], check=True)
    subprocess.run(prefix + [str(patch)], check=True)
    print("Applied IDAX AgentENV storage patch.")


if __name__ == "__main__":
    main()
