"""Run the two serial, counterbalanced S/I sweeps on one prepared host."""
import argparse
from pathlib import Path

from evaluation.workloads.runner.policy import EXPLORE_STRATEGIES, EXPLORE_TASKS
from evaluation.setup.experiment.readiness import (
    CPUS, RUN, RECHECKS, CROSSED, execute, intervals, seed_info, sample, settle, quiet,
)

ROUNDS = ("r1", "r2")


def schedule(round_name):
    """Each task sees all policies, with both pair and graph order reversed in r2."""
    order = []
    for offset in range(len(EXPLORE_STRATEGIES)):
        for index, task in enumerate(EXPLORE_TASKS):
            strategy = EXPLORE_STRATEGIES[(index + offset) % len(EXPLORE_STRATEGIES)]
            name = f"{task}-{strategy}"
            arms = "SC" if (index + offset) % 2 == 0 else "CS"
            order.extend((name, arm) for arm in arms)
    if round_name not in ROUNDS:
        raise ValueError("unknown round")
    return order if round_name == "r1" else order[::-1]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("round", choices=ROUNDS)
    args = parser.parse_args()
    execute(args.base.resolve(strict=True), args.round, schedule(args.round))
