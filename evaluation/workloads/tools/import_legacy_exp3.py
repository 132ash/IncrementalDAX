#!/usr/bin/env python3
"""Copy the complete frozen Exp3 trees and normalize their seven recorded paths."""
from __future__ import annotations

import csv
import io
import json
import math
import subprocess

from catalog import LEGACY
from common import (REPO, ROOT, file_sha, read_json, refresh_registry, sequence_sha,
                    sha256, write_bytes, write_json, write_jsonl)


def normalize_legacy(directory, rollout):
    paths = read_json(directory / "rollouts.json")
    sampling = read_json(directory / "agent-sampling.json")
    segments = {s["segment"]: (i, s) for i, s in enumerate(sampling["segments"])}
    result = []
    for name in paths[rollout]:
        segment_index, segment = segments[name]
        # csv's default quote handling changes literal shell quotes. TSV values
        # here are pre-escaped shell commands, not RFC4180 quoted CSV fields.
        rows = list(csv.DictReader(io.StringIO((directory / "segments" / name / "actions.tsv").read_text()),
                                   delimiter="\t", quoting=csv.QUOTE_NONE))
        actions = segment["actions"]
        if len(rows) != len(actions):
            raise ValueError(f"legacy action count changed: {directory}/{name}")
        calls = []
        for turn, message in enumerate(segment.get("conversation", [])):
            if message.get("role") != "assistant":
                continue
            tools = message.get("tool_calls", [])
            tokens = message.get("usage", {}).get("completion_tokens")
            basis = "assistant_turn_once"
            if tokens is None:
                text = (message.get("content") or "") + "".join(c.get("function", {}).get("arguments", "") for c in tools)
                tokens = math.ceil(len(text) / 4)
                source = "char_estimated"
            else:
                source = "exact"
            for j, call in enumerate(tools):
                args = json.loads(call["function"]["arguments"])
                calls.append((args.get("command"), turn, tokens if j == 0 else 0, source, basis))
        matched = len(calls) == len(actions) and all(c[0] == a["command"] for c, a in zip(calls, actions))
        for i, (row, action) in enumerate(zip(rows, actions)):
            _, turn, tokens, token_source, basis = calls[i] if matched else (None, i, None, "unavailable", "not_recorded")
            result.append(dict(step_id=len(result) + 1, tool="bash", command=row["command"], cwd="/testbed",
                               expected_exit_code=action.get("exit_code"), output_tokens=tokens, token_source=token_source,
                               token_basis=basis, source_turn_index=turn,
                               source_locator=f"segments/{name}/actions.tsv#line={i+2}",
                               execution={"mode": "bash", "shell_options": ["pipefail"]},
                               legacy_action_ref=f"/segments/{segment_index}/actions/{i}"))
    return result


def copy_bytes(source, relative):
    """Rebase only documentation links. Executable inputs remain byte-for-byte copies."""
    data = (source / relative).read_bytes()
    if str(relative) == "README.md":
        data = data.replace(b"(../../../../../docs/", b"(../../../../../../docs/")
        data = data.replace(b"(../../README.md)", b"(../../../../../../moti/experiments/exp3-RL-fork/README.md)")
    return data


def import_legacy(root=ROOT, repo=REPO):
    for task_id, name in LEGACY.items():
        source = repo / "moti/experiments/exp3-RL-fork/workloads" / name
        task = root / "tasks" / task_id
        destination = task / "trajectories/legacy_exp3"
        files = []
        for path in sorted(source.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            rel = path.relative_to(source)
            data = copy_bytes(source, rel)
            write_bytes(destination / rel, data)
            files.append(dict(path=str(rel), sha256=sha256(data)))
        sampling = read_json(destination / "agent-sampling.json")
        revision = subprocess.check_output(["git", "-C", str(repo), "log", "-1", "--format=%H", "--", str(source)], text=True).strip()
        if not revision:
            raise ValueError("legacy source must have a committed revision")
        provenance = read_json(task / "provenance.json")
        provenance["trajectories"] = [p for p in provenance["trajectories"] if p["split"] != "legacy_exp3"]
        for role in sorted(read_json(source / "rollouts.json")):
            steps = normalize_legacy(destination, role)
            rollout_id = "legacy-exp3-" + role
            normalized = "trajectories/normalized/" + rollout_id + ".jsonl"
            write_jsonl(task / normalized, steps)
            provenance["trajectories"].append(dict(
                rollout_id=rollout_id, split="legacy_exp3", source_kind="legacy_moti_deepseek_sample",
                repo_id="132ash/IncrementalDAX", revision=revision,
                source_path=str((source / "agent-sampling.json").relative_to(repo)),
                source_url=f"https://github.com/132ash/IncrementalDAX/blob/{revision}/" + str((source / "agent-sampling.json").relative_to(repo)),
                model_name=sampling["model"], sampling_params={"description": sampling.get("sampling"), "role": role},
                raw_sha256=file_sha(source / "agent-sampling.json"), normalized_sha256=file_sha(task / normalized),
                sequence_sha256=sequence_sha(steps), step_count=len(steps), upstream_passed=None,
                fetched_at=sampling.get("sampled_at_utc", "unreported"), normalized_path=normalized,
                parser="legacy_exp3_v1", raw_cache_key=None, source_files=files,
                notes=["Frozen historical rollout, excluded from public_multi counts.",
                       "Normalized executable commands are the byte-preserved TSV commands; original assistant calls remain in agent-sampling.json."] ))
        provenance["trajectories"].sort(key=lambda p: (p["split"], p["rollout_id"]))
        write_json(task / "provenance.json", provenance)
        # This is deliberately the old schema, not a newly invented DAG.
        write_bytes(task / "topologies/legacy_exp3_rollouts.json", (source / "rollouts.json").read_bytes())
        manifest = read_json(task / "manifest.json")
        manifest["base_commit"] = read_json(source / "task.json").get("base_commit")
        write_json(task / "manifest.json", manifest)
    refresh_registry(root)


if __name__ == "__main__":
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    import_legacy(args.root)
    print("Imported 21 legacy trajectories; all executable inputs remain byte-identical.")
