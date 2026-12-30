"""Verify flagged graphs in separate batches, preserving both complete sweeps."""
import argparse
from pathlib import Path

from .audit import recheck_order, tables
from .run import CROSSED, RECHECKS, execute


def main(base, cross):
    labels = tables(base, recheck=cross)["flagged"]
    if not labels:
        return
    print(labels, flush=True)
    for rnd in CROSSED if cross else RECHECKS:
        execute(base, rnd, recheck_order(labels, rnd))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("--cross", action="store_true", help="swap arms while keeping graph positions")
    args = parser.parse_args()
    main(args.base.resolve(strict=True), args.cross)
