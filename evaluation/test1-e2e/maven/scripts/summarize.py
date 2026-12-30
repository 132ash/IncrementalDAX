"""Export the Maven example's public tables from verified, private receipts."""
import argparse
from collections import defaultdict
import csv
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
from shutil import copyfile

from evaluation.workloads.common.graphs.rollout_inventory import approved
from evaluation.workloads.common.graphs.trie import expand
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.tasks.maven import deep, maven_prefix

TABLES = ("status", "diagnostics", "versions", "operations", "cost", "effects", "saves")
SAMPLE = ("graph digest decisions sample_tools failed_tools sample_fixed submitted pruned passed terminals "
          "saves forks provider_attempts provider_unknown verified_tokens estimated_usd").split()


def read(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def write(path, records, fields=None):
    rows = list(records)
    with path.open("x", newline="") as stream:
        out = csv.DictWriter(stream, fieldnames=fields or list(rows[0]), extrasaction="ignore", lineterminator="\n")
        out.writeheader()
        out.writerows(rows)


def branches(graph, control):
    check(graph["digest"] == control["digest"], "wrong TVCache tree")
    paths = {p["id"]: p for wave in graph["waves"] for p in wave["paths"]}
    for cut in control["branch_depths"]:
        name = cut["node"]
        node = paths[name]
        children = [p for p in paths.values() if p["parent"] == name]
        check(len(children) == cut["children"], "branch width changed")
        pairs = sum(len(a["traces"]) * len(b["traces"]) for a, b in combinations(children, 2))
        yield dict(digest=graph["digest"], node=name, parent=node["parent"], depth=cut["depth"],
                   traces=" ".join(node["traces"]), children=" ".join(p["id"] for p in children),
                   pairs_at_depth=pairs)


def projections(graph, control):
    """Disclose exactly which investigations each derived path retains."""
    for path in expand(graph["waves"]):
        name = path["id"]
        tools = [op for op in path["ops"] if op["kind"] == "TOOL"]
        steps = deep.steps(name)
        check(len(tools) + 2 == len(steps), "wrong projection length")
        omitted = sorted(set(deep.steps(deep.DONOR)) - set(steps))
        yield dict(digest=graph["digest"], source=control["base_digest"], profile=control["profile"],
                   donor=deep.DONOR, path=name, omitted=" ".join(map(str, omitted)), tools=len(tools),
                   failed_tools=sum(op["status"] != 0 for op in tools),
                   artifact=path["ops"][-2]["expected"], verdict=path["ops"][-1]["expected"])


def peaks(rows):
    groups = defaultdict(list)
    for row in rows:
        if row["subset"] != "all" and (row["scope"] == "intersection" or row["cut"] != "graph"):
            continue
        groups[tuple(row[k] for k in ("graph", "scope", "baseline", "cut", "subset"))].append(row)
    for group in groups.values():
        paired = [r for r in group if r["status"] == "paired"]
        if paired:
            yield max(paired, key=lambda r: float(r["G_mib"]))
        else:
            item = next((r for r in group if r["status"] == "no_observed_pair"), group[0])
            yield {k: item[k] for k in ("graph", "digest", "scope", "baseline", "cut", "subset", "aligned",
                                      "unaligned", "status", "unaligned_S", "unaligned_D", "unaligned_I")}


def same_point(rows):
    """Compare S and D on the exact same readers at D's largest three-way saving."""
    joint = [r for r in rows if r["scope"] == "intersection" and r["cut"] == "graph"]
    for graph in dict.fromkeys(r["graph"] for r in joint):
        candidates = [r for r in joint if r["graph"] == graph and r["baseline"] == "D"
                      and r["subset"] == "all" and r["status"] == "paired"]
        if candidates:
            chosen = max(candidates, key=lambda r: float(r["G_mib"]))
            for row in joint:
                if (row["subset"] in ("all", "after_clear_mapped") and
                        all(row[key] == chosen[key] for key in ("graph", "point", "progress"))):
                    yield row


def timing(base, row):
    """Bracket the first host sample reporting the final cgroup memory peak."""
    directory = base / "-".join(row[k] for k in ("graph", "round", "variant"))
    folder, = (directory / "replay").glob("*/*")
    data = (folder / "result.json").read_bytes()
    check(sha256(data).hexdigest() == row["result_sha256"], "changed run")
    result = json.loads(data)
    check(result["status"] == "PASS" and result["graph_id"] == row["digest"], "wrong cost input")
    events = result["events"]
    fork = min(e["start_ns"] for e in events if e["kind"] == "FORK")
    first = min((e for e in events if e["kind"] == "SNAPSHOT"), key=lambda e: e["start_ns"])
    previous = None
    with (folder / "monitor/host-timeseries.jsonl").open() as stream:
        for line in stream:
            sample = json.loads(line)
            elapsed = sample["monotonic_ns"] - result["rollout_start_monotonic_ns"]
            if not 0 <= elapsed <= result["elapsed_ns"]:
                continue
            if sample["memory_peak"] == result["memory_peak_bytes"]:
                check(previous is not None, "missing sample before peak")
                return dict(graph=row["graph"], round=row["round"], variant=row["variant"],
                            result_sha256=row["result_sha256"], peak_bytes=sample["memory_peak"],
                            previous_ns=previous, observed_ns=elapsed, first_save_start_ns=first["start_ns"],
                            first_save_end_ns=first["end_ns"], first_fork_ns=fork,
                            forks_started=sum(e["kind"] == "FORK" and e["start_ns"] < previous for e in events))
            previous = elapsed
    raise ValueError("no in-run peak sample")


def export(batch, report, out):
    base = batch / "controlled"
    tv, _, _ = approved(base, scope="maven")
    control = json.loads((base / "audit/control.json").read_bytes())
    check(control["profile"] in (maven_prefix.PROFILE, deep.PROFILE), "expected the controlled Maven experiment")
    graph = read_graph(tv)
    check(any(r["graph"] == tv.stem and r["digest"] == graph["digest"] and
              r["diagnostics"] == r["timing"] == "verified" for r in read(report / "status.csv")),
          "missing verified TVCache comparison")
    out.mkdir(mode=0o700)
    for name in TABLES:
        copyfile(report / f"{name}.csv", out / f"{name}.csv")
    if control["profile"] == deep.PROFILE:
        from .page_cache import timing as windows
        write(out / "projections.csv", projections(graph, control))
        write(out / "windows.csv", windows(base, report))
    else:
        write(out / "sampling.csv", read(batch / "audit/sampling.csv"), SAMPLE)
    write(out / "tree.csv", branches(graph, control))
    sharing = read(report / "sharing.csv")
    write(out / "sharing-peaks.csv", peaks(sharing), list(sharing[0]))
    write(out / "shared-at-peak.csv", same_point(sharing), list(sharing[0]))
    write(out / "peak-timing.csv", (timing(base, r) for r in read(report / "cost.csv") if r["solo"] == "0"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path, help="private sampling batch containing controlled/")
    parser.add_argument("report", type=Path, help="verified report directory")
    parser.add_argument("output", type=Path, help="new private directory")
    args = parser.parse_args()
    export(args.batch, args.report, args.output)
