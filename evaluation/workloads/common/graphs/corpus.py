"""Read the published rollout inputs without a provider, VM or private result log."""
import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from evaluation.workloads.common.graphs.portable import portable
from evaluation.workloads.common.graphs.rollout_inventory import approved
from evaluation.workloads.common.sampling.rollout import logical_paths
from evaluation.workloads.runner.events import canonical, check
from evaluation.workloads.runner.policy import GRAPHS
from evaluation.workloads.runner.run import read_graph, read_trajectory
from evaluation.workloads.tasks.maven import jvm

TRACES = GRAPHS.parent / "trajectories"
NATURAL = {"c4": "40N9xYUg", "maven": "tdBcsxQa"}
CONTROLLED = {"maven-prefix": "tdBcsxQa", "maven-stages": "nZFxdK9O"}
TV = "maven-rollout-tvcache.json"


def public_trace(raw):
    """Retain the sampled order, including discovery, waits and failures, without output text."""
    lines = []
    for number, wave in enumerate(raw["waves"], 1):
        for path in wave["paths"]:
            for i, op in enumerate(path["ops"], 1):
                row = dict(wave=number, path=path["id"], parent=path["parent"], save=path["save"],
                           index=i, kind=op["kind"])
                if op["kind"] == "WAIT":
                    row.update(ns=op["ns"], turn=op["turn"])
                else:
                    row.update({key: op[key] for key in ("command", "stdin", "timeout", "expected")})
                    row.update(status=op["feedback"]["exit_code"], timed_out=op["feedback"]["timed_out"])
                lines.append(canonical(row) + b"\n")
    return b"".join(lines)


def verify_trace(path, graph, record, raw):
    data = path.read_bytes()
    check(sha256(data).hexdigest() == record["trace_sha256"]
          and graph["sample_digest"] == record["sample_digest"]
          and graph["digest"] == record["digest"], f"wrong source for {path.name}")
    steps = [json.loads(line) for line in data.splitlines()]
    executed = [s for s in steps if s["kind"] != "WAIT"]
    original = ((p, i, op) for p in logical_paths(graph) for i, op in enumerate(p["ops"]))
    for row, (branch, i, op) in zip(executed, original, strict=True):
        check(row["path"] == branch["id"] and row["parent"] == branch.get("parent")
              and row["save"] == branch.get("save")
              and all(row[k] == op[k] for k in ("kind", "command", "stdin", "timeout", "status")),
              f"changed operation in {path.name}")
        # A TVCache recheck may retain a different clock. The tree keys on the original donor.
        if row["expected"] != op["expected"]:
            check(graph["strategy"] == "rollout-tvcache" and "replay_expected" in op
                  and graph["turns"][branch["id"]][i]["reuse"]["expected"] == op["expected"],
                  f"changed feedback in {path.name}")
    if raw:
        source = read_trajectory(path.parent / "raw" / path.stem / "trajectory.json")
        check(data == public_trace(source) and portable(source) == graph, f"changed sample {path.name}")
    return sum(s["kind"] == "TOOL" for s in executed)


def restore_tree(natural, delta):
    """Controlled trees share the complete natural TVCache waves and model receipts."""
    check(set(delta) == {"digest", "control", "waves"} and "original_waves" not in delta["control"]
          and delta["control"]["base_digest"] == natural["digest"], "wrong controlled tree source")
    control = dict(delta["control"], original_waves=natural["waves"])
    return dict(natural, control=control, digest=delta["digest"], waves=delta["waves"])


def assemble(name, dest):
    task = "maven" if name in CONTROLLED else name
    base = GRAPHS / "rollout" / task / NATURAL[task]
    sources = approved(base, scope=task)
    (dest / "audit").mkdir(parents=True)
    shutil.copyfile(base / "audit/manifest.csv", dest / "audit/manifest.csv")
    if name in CONTROLLED:
        original = read_graph(base / "frozen" / TV)
        branch = GRAPHS / "rollout/maven" / CONTROLLED[name] / "controlled"
        tree = restore_tree(original, json.loads((branch / "tvcache.delta.json").read_bytes()))
        for file in ("control.json", "jvm.json", "space.json"):
            shutil.copyfile(branch / "audit" / file, dest / "audit" / file)
    (dest / "frozen").mkdir()
    for file in [base / "frozen" / (task + ".input.json"), *sources]:
        target = dest / "frozen" / file.name
        if name in CONTROLLED and file.name == TV:
            target.write_bytes(canonical(tree) + b"\n")
        else:
            shutil.copyfile(file, target)
    paths = approved(dest, scope=task)
    if name in CONTROLLED:
        for path in paths:
            check(jvm.load(dest, read_graph(path)), "missing Maven reader")
    return paths


def verify(raw=False):
    with (TRACES / "index.csv").open(newline="") as stream:
        records = list(csv.DictReader(stream))
    index = {r["graph"]: r for r in records}
    check(len(index) == len(records), "duplicate trajectory")
    for task, batch in NATURAL.items():
        for src in approved(GRAPHS / "rollout" / task / batch, scope=task):
            graph = read_graph(src)
            path = TRACES / task / batch / (src.stem + ".jsonl")
            count = verify_trace(path, graph, index.pop(src.stem), raw)
            print(src.stem, count, "sample TOOL", graph["digest"])
    check(not index, "extra trajectory")
    for name in CONTROLLED:
        with TemporaryDirectory() as tmp:
            dest = Path(tmp)
            assemble(name, dest)
            print(name, read_graph(dest / "frozen" / TV)["digest"])


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    actions.add_parser("verify").add_argument("--raw", action="store_true")
    export = actions.add_parser("export")
    export.add_argument("name", choices=[*NATURAL, *CONTROLLED])
    export.add_argument("output", type=Path)
    args = cli.parse_args()
    if args.action == "verify":
        verify(args.raw)
        return
    target = args.output
    if (not target.is_absolute() or target.resolve() != target or target.exists()
            or target.is_relative_to(GRAPHS.parents[2])):
        cli.error("expected a fresh absolute output directory outside the repository without symlinks")
    with TemporaryDirectory(dir=target.parent) as tmp:
        assemble(args.name, Path(tmp))
        shutil.copytree(tmp, target)
    print(target)


if __name__ == "__main__":
    main()
