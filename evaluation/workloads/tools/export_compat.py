#!/usr/bin/env python3
"""Export frozen legacy traces and original ASB config views without changing consumers."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile

from catalog import LEGACY
from common import REPO, ROOT, file_sha, read_json, write_bytes, write_json
from evaluation.workloads.contracts import adapter_spec


def export(root, destination, repo=REPO):
    destination = Path(destination).resolve()
    for protected in [repo / p for p in ("moti", "idaxfs", "baselines", "evaluation/AgentSandboxBench", "evaluation/workloads/tasks")]:
        if destination == protected or destination.is_relative_to(protected):
            raise ValueError("export destination is a protected input tree")
    mapping = dict(schema_version="1.0", legacy={}, asb={})
    for manifest_path in sorted((root / "tasks").glob("*/manifest.json")):
        task, spec = manifest_path.parent, read_json(manifest_path)
        task_id = task.name
        if spec["legacy_moti_ref"]:
            old_name = LEGACY[task_id]
            frozen = task / "trajectories/legacy_exp3"
            for path in sorted(frozen.rglob("*")):
                if path.is_file():
                    relative = path.relative_to(frozen)
                    data = path.read_bytes()
                    if relative == Path("README.md"):
                        data = (repo / spec["legacy_moti_ref"] / relative).read_bytes()
                    write_bytes(destination / "legacy_exp3" / old_name / relative, data)
                    write_bytes(destination / "paper_eval/tasks" / old_name.removesuffix("-rl-fork") / "trace" / relative, data)
            mapping["legacy"][task_id] = dict(workload="legacy_exp3/" + old_name,
                paper_eval_trace="paper_eval/tasks/" + old_name.removesuffix("-rl-fork") + "/trace",
                base_commit=spec["base_commit"], image=spec["image"],
                preparation="Use the existing paper_eval fixture/image preparation for identity.json; this export preserves trace inputs only.")
        if spec["asb_config_ref"]:
            write_json(destination / "asb/configs/workloads" / (task_id + ".json"), adapter_spec(task))
            for path in sorted((task / "compat").glob("*.json")):
                target = destination / "asb/configs" / path.name
                if target.exists() and target.read_bytes() != path.read_bytes():
                    raise ValueError("conflicting compatibility config: " + str(target))
                write_bytes(target, path.read_bytes())
            mapping["asb"][task_id] = "asb/configs/workloads/" + task_id + ".json"
    write_json(destination / "compatibility.json", mapping)
    return mapping


def check_export(root=ROOT, repo=REPO):
    with tempfile.TemporaryDirectory(prefix="idax-workloads-compat-") as temporary:
        destination = Path(temporary)
        mapping = export(root, destination, repo)
        files, action_files = 0, 0
        for task_id, names in mapping["legacy"].items():
            source = repo / "moti/experiments/exp3-RL-fork/workloads" / LEGACY[task_id]
            for path in sorted(source.rglob("*")):
                if not path.is_file() or "__pycache__" in path.parts:
                    continue
                for base in (names["workload"], names["paper_eval_trace"]):
                    copied = destination / base / path.relative_to(source)
                    if copied.read_bytes() != path.read_bytes():
                        raise ValueError("legacy compatibility differs: " + str(path))
                files += 1
                action_files += path.name == "actions.tsv"
        # Invoke the actual ASB schema reader in read-only mode. No task command
        # is run, no VM is started, and no ASB file is edited.
        script = repo / "evaluation/AgentSandboxBench/scripts/workload_registry.py"
        module_spec = importlib.util.spec_from_file_location("asb_compat_registry", script)
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        loaded = module.load_registry(destination / "asb/configs/workloads")
        if set(loaded) != set(mapping["asb"]):
            raise ValueError("ASB exported registry coverage differs")
        for task_id, value in loaded.items():
            spec = read_json(root / "tasks" / task_id / "manifest.json")
            if spec["compatibility"]["historical_sha256"] != file_sha(destination / mapping["asb"][task_id]):
                raise ValueError("ASB export changed bytes")
            config = value["adapter"].get("config", value["adapter"].get("recorded_config"))
            if config:
                exported = destination / "asb" / config
                if exported.read_bytes() != (repo / "evaluation/AgentSandboxBench" / config).read_bytes():
                    raise ValueError("ASB referenced adapter config differs")
        return dict(legacy_tasks=len(mapping["legacy"]), legacy_files=files,
                    byte_identical_actions_tsv=action_files, asb_configs=len(loaded))


if __name__ == "__main__":
    import argparse
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        print("PASS", json.dumps(check_export(args.root), sort_keys=True))
    elif args.output:
        export(args.root, args.output)
        print("Exported compatibility views to", args.output)
    else:
        parser.error("supply --check or --output DIRECTORY")
