"""Recheck the selection runs from private batches. Write only aggregate data."""

import argparse
import json
from pathlib import Path

from evaluation.workloads.portable import portable
from evaluation.workloads.runner import audit, metrics, ram_verify
from evaluation.workloads.runner.engine import graph_id
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.vm.dax_evidence import validate_dax


def read(file):
    return json.loads(file.read_bytes())


def measurement(label, graph, arm, folder):
    r = read(folder / "result.json")
    m = metrics.metrics(r)
    check(m["arm"] == arm and m["graph"] == graph["digest"] == graph_id(graph)
          and r["input_digest"] == graph["input"]["input_digest"]
          and r["fair"] and r["prepared_cache_verified"] and m["wait"] == "zero"
          and m["cap_gib"] == CAPS[label] and not m["reclaim"] and not m["switches"]
          and m["durable_flush"] is True and m["oom_kill"] == 0, "wrong run " + label)
    metrics.verify_events(graph, r)
    audit.check_policy(r, arm)
    check(list(audit.readbacks(r)), "no switch readbacks")
    ram_verify.validate_audit(r, read(folder / "ram-verified.json"))
    validate_dax(r["events"], r["backend"], fair=True)
    saves = [e["dax"]["capture"] for e in r["events"] if e["kind"] == "SNAPSHOT"]
    tools = [e for e in r["events"] if e["kind"] == "TOOL"]
    children = [e for e in tools if "restore_to_first_ns" in e]
    candidates = [e for e in children if e["branch_id"] in ("p0", "p1", "p2", "p3")]
    if graph.get("origin") == "controlled":
        check(len(candidates) == 4, "candidate tools not observed")
    return dict(arm=arm, seconds=m["seconds"], peak_gib=m["peak_gib"], gib_s=m["gib_s"],
                tool_p95_ms=metrics.percentile([e["elapsed_ns"] for e in tools], .95) / 1e6,
                first_tool_p50_ms=metrics.percentile([e["elapsed_ns"] for e in children], .50) / 1e6,
                candidate_root_read_mib=(sum(metrics.blocks(e, "read") for e in candidates) / metrics.M
                                         if candidates else None),
                read_mib=m["read_mib"], write_mib=m["write_mib"], ram_mib=m["ram_mib"],
                incremental_pages=sum(s["incremental_installed_pages"] for s in saves),
                cap_hits=m["cap_hits"], passed=m["passed"], ends=m["ends"], build=m["build"])


def compare(base, tag, label, graph):
    target = read(base / "target.json")
    check(target["optimization_build"] == "standard-kvm-wake" and target["ram_lower"] == "buffered"
          and target["guest_expedited"] is True, "wrong build")
    pair = [measurement(label, graph, arm, base / "replay" / label / arm) for arm in "SC"]
    check(pair[0]["build"] == pair[1]["build"] and pair[0]["incremental_pages"] == 0,
          "unpaired builds or incorrect control")
    for row in pair:
        yield dict(series=tag, name=label, digest=graph["digest"], **row)


def coverage(root):
    """Every new graph has either a verified capture or an independent replay."""
    sources = {"django-bpo": "dj", "xarray-tvcache": "xa", "xarray-patr": "xa",
               "ruff-tvcache": "ruff-w"}
    for name in CAPS:
        graph = read_graph(GRAPHS / (name + ".json"))
        task = graph["task"]
        if graph.get("origin") == "controlled":
            folder = root / (task + "-a2") / "record" / name
            raw = read(folder / "graph.json")
            check(portable(raw) == graph, "capture differs from publication")
            digest, arm, action = raw["digest"], "A", "record"
        elif name in sources:
            arm = "S" if task == "ruff" else "A"
            folder = root / sources[name] / "replay" / name / arm
            digest, action = graph["digest"], "replay"
        else:
            continue
        result = read(folder / "result.json")
        m = metrics.metrics(result)
        check(m["graph"] == digest and m["arm"] == arm
              and result["input_digest"] == graph["input"]["input_digest"], "wrong graph")
        metrics.verify_events(graph, result)
        q = metrics.quality(graph)
        yield dict(name=name, action=action, arm=arm, waves=q["frontier"], tools=q["calls"],
                   forks=q["forks"], saves=q["saves"], hits=q["cache_hits"], scores=q["scores"],
                   artifacts=sum(e["kind"] == "ARTIFACT" for e in result["events"]),
                   verified=m["ends"], passed=m["passed"], seconds=m["seconds"])


def main(root, dest):
    rows = []
    # The first designs are retained as private screening receipts. Their
    # commands differ from the published suite, so use their own frozen input.
    for task in ("sqlite", "c4", "hf"):
        label = task + "-bpo"
        pilot = read(root / "frozen" / (label + ".json"))
        rows.extend(compare(root / (task + "-w"), "pilot", label, pilot))
    for task in ("sqlite", "c4", "hf", "ruff"):
        label = task + ("-tvcache" if task == "ruff" else "-bpo")
        batch = task + ("-w" if task == "ruff" else "-w2")
        rows.extend(compare(root / batch, "frozen", label, read_graph(GRAPHS / (label + ".json"))))
    label = "sqlite-bpo"
    graph = read_graph(GRAPHS / (label + ".json"))
    middle = measurement(label, graph, "M", root / "sqlite-m" / "replay" / label / "M")
    reference = next(r for r in rows if r["series"] == "frozen" and r["name"] == label)
    check(middle["build"] == reference["build"] and middle["incremental_pages"] == 0,
          "unmatched M control")
    rows.append(dict(series="ablation", name=label, digest=graph["digest"], **middle))
    runs = list(coverage(root))
    check(len(runs) == 13, "missing new captures or replays")
    dest.mkdir(parents=True, exist_ok=False)
    metrics.dump(dest / "coverage.csv", runs)
    metrics.dump(dest / "pairs.csv", rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("dest", type=Path)
    args = parser.parse_args()
    main(args.root, args.dest)
