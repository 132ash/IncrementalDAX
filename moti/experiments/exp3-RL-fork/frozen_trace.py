#!/usr/bin/env python3
"""Validate frozen BPO workloads and count shared prefixes for Exp3 reports."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

WORKLOADS = Path(__file__).resolve().parent / "workloads"
PRETTIER = "prettier-6604-rl-fork"
PRETTIER_ROLLOUTS = {
    "backbone": ["read_repo", "read_typescript", "core_patch", "core_verify", "backbone_finish"],
    **{f"early_{i}": ["read_repo", "read_typescript", "early_inspect", f"early_{i}"] for i in range(1, 4)},
    **{f"late_{i}": ["read_repo", "read_typescript", "core_patch", "core_verify", "late_inspect", f"late_{i}"] for i in range(1, 4)},
}


def trie_segment_count(trace: dict[str, list[str]]) -> int:
    prefixes = set()
    for path in trace.values():
        prefix: tuple[str, ...] = ()
        for segment in path:
            prefix += (segment,)
            prefixes.add(prefix)
    return len(prefixes)


def check_prefixes(rollouts: dict[str, list[str]]) -> None:
    expected_roles = {"backbone", "early_1", "early_2", "early_3", "late_1", "late_2", "late_3"}
    if set(rollouts) != expected_roles or len(rollouts["backbone"]) != 5:
        raise SystemExit("invalid BPO rollout graph")
    backbone = rollouts["backbone"]
    for role in sorted(expected_roles - {"backbone"}):
        expected_prefix = backbone[:2] if role.startswith("early") else backbone[:4]
        if rollouts[role][:len(expected_prefix)] != expected_prefix or len(rollouts[role]) != len(expected_prefix) + 2:
            raise SystemExit(f"invalid BPO prefix for {role}")


def validate(root: Path) -> None:
    rollouts = json.loads((root / "rollouts.json").read_text())
    if root.name == PRETTIER:
        if rollouts != PRETTIER_ROLLOUTS:
            raise SystemExit("rollout graph differs from the frozen BPO schedule")
        minimum_actions = 1
    else:
        check_prefixes(rollouts)
        minimum_actions = 2
    for segment in {item for path in rollouts.values() for item in path}:
        path = root / "segments" / segment / "actions.tsv"
        lines = path.read_text().splitlines()
        if not lines or lines[0] != "step\tsha256\tcommand":
            raise SystemExit(f"invalid header: {segment}")
        rows = [line.split("\t", 2) for line in lines[1:]]
        if len(rows) < minimum_actions:
            raise SystemExit(f"too few actions: {segment}")
        for index, row in enumerate(rows, 1):
            if len(row) != 3:
                raise SystemExit(f"invalid fields: {segment}/{index}")
            step, sha256, command = row
            if step != f"{index:03}" or sha256 != hashlib.sha256(command.encode()).hexdigest():
                raise SystemExit(f"invalid action: {segment}/{index}")
            if "\n" in command or "\t" in command:
                raise SystemExit(f"multiline action: {segment}/{index}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workload", choices=sorted(p.parent.name for p in WORKLOADS.glob("*/rollouts.json")))
    validate(WORKLOADS / parser.parse_args().workload)
    print("frozen BPO trace valid")
