"""Audit the stopped parent diagnostics and matched, zero-recorded-wait costs."""
from collections import defaultdict
from importlib import import_module
from pathlib import Path
from statistics import median
import sys

from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.vm.host_source import handoff_reads

sprint = import_module("improvements.standard-kvm.results.sprint.recompute")
probe = import_module("improvements.standard-kvm.tests.parent_wait")
p = sprint.p
SLIM = "slim-buffered"
CANDIDATE = "handoff-buffered"
BUILDS = {SLIM: "2f2f0704c8171bc6be6b55024d8629700fa6d57f065de19b48c080b3399e573f",
          CANDIDATE: "864739ab1818a80633df5fbd60fe54e9df29287993aeb92d9fef33c5558be2ed"}
RUNNER = "b362ecd4b46d59ddb71aa599b7ae06af1c5e1072e1fd2c857c85409f03500137"
INITIAL = "58bd2bd50287ddd209459e12d38a976369dc49590955a3b3c953ecb9a289fadc"
PLACEMENT_RUNNER = "99b1aec8ea10ebf393f9ee6333534cbb59691922c882949edb591d21f6a4b60b"
PLACEMENT = {
    "placement-buffered": "d1449d14776d505480f0ae6d613c6eac347cbc4f63a9de1a5bb8030b0158158e",
    "handoff-placement-buffered": "9cac668e0dc6d58ab9b5a1fdea219739672b1f80fa9ec828bd2cef86e35eb908",
}


def advice(folder, result, enabled):
    _, _, _, cap = probe.parent(result)
    rows = list(p.report.jsonlines(folder / "host-source.jsonl"))
    cold = [r for r in rows if r["stage"] == "exit" and r["cold"]]
    p.check(len(cold) == 1, "no cold VM")
    if not enabled:
        p.check(all("handoff_reads" not in r["stats"] for r in rows), "candidate in control")
        return dict(base_pages=cap["base_installed_pages"])
    for row in rows:
        handoff_reads(row, row["cold"], row["stage"])
    c = cold[0]["stats"]["handoff_reads"]
    p.check(c["batches"] == 1 and c["ranges"] and c["failed"] == c["skipped"] == 0
            and c["bytes"] == cap["base_installed_pages"] * 4096, "missing, failed or clipped advice")
    return dict(base_pages=cap["base_installed_pages"], ranges=c["ranges"], advice_B=c["bytes"],
                advice_ns=c["ns"], skipped_B=c["skipped"], failed=c["failed"])


def gates(root, out, builds, runner):
    controls = {}
    for arm, build in builds.items():
        cell = root / arm
        checks = p.validate_screen(root, arm)
        lock = p.load(cell / "lock.json")
        controls[arm] = lock
        p.check(lock["build"] == build and sprint.scripts(lock) == runner, "different gate")
        for label in ("gate", "ept1"):
            folder = cell / "files" / label
            result = p.load(folder / "result.json")
            out["gates"].append(dict(arm=arm, case=label, graph=result["graph_id"], build=build,
                private=sum(t["external_private"] for t in checks["ioctls"]),
                lost=sum(t["lost"] for t in checks["ioctls"]),
                **advice(folder, result, arm.startswith("handoff-"))))
    old, new = [c["artifacts"] for c in controls.values()]
    p.check(old.keys() == new.keys() and {k for k in old if old[k] != new[k]} == {"firecracker"},
            "expected only a VMM change")
    return controls


def qualify(root, out):
    controls = gates(root, out, BUILDS, RUNNER)
    graphs = {}
    for name, arm in (("diag", SLIM), ("verified", CANDIDATE)):
        cell = root / name
        lock = p.load(cell / "lock.json")
        p.check(sprint.scripts(lock) == (INITIAL if name == "diag" else RUNNER)
                and lock == dict(controls[arm], scripts=lock["scripts"]), "different observer inputs")
        for label in (["write"] if name == "diag" else []) + ["pread", "random", "shuffle"]:
            folder = cell / "files" / label
            t, result = p.audit(cell, "C", 0, label, lock)
            p.check(graphs.setdefault(label, t["graph"]) == t["graph"], "different trace graphs")
            es = result["events"]
            gap = es[2]["start_ns"] - es[1]["end_ns"]
            if label == "write":
                proof = dict(status="observer_failed", gap_ns=gap)
            else:
                proof = p.load(folder / "wait.json")
                p.check(proof["events"] and proof["samples"] >= 2 and proof["lost"] == 0
                        and proof["gap_ns"] == gap, "incomplete trace")
                proof["status"] = "complete"
            out["traces"].append(dict(arm=arm, case=label, **proof, **advice(folder, result, arm == CANDIDATE)))
    cell = root / "latency"
    lock = p.load(cell / "lock.json")
    p.check(lock == controls[CANDIDATE], "another scheduler sample build")
    for label in ("pread", "write"):
        folder = cell / "files" / label
        row, result = p.audit(cell, "C", 0, label, lock)
        save, retire, _, _ = probe.parent(result)
        advice(folder, result, True)
        t = p.load(folder / "flow.json")
        gap = retire["start_ns"] - save["end_ns"]
        p.check(row["graph"] == graphs[label] and t["gap_ns"] == gap and t["events"] and not t["lost"]
                and t["samples"] > 2 and 0 < t["span_ns"] <= gap and 0 <= t["cpu_ns"] <= 2*t["span_ns"]
                and t["queue_ns"] >= 0, "incomplete scheduling sample")
        tap = [n for op, n in t.pop("tap") if op in ("readv", "writev")]
        p.check(tap == sorted(tap) and 0 < tap[0] <= tap[-1] < gap, "bad TAP interval")
        out["flow"].append(dict(case=label, **t, first_ns=tap[0], last_ns=tap[-1],
                                longest_ns=max(b-a for a, b in zip(tap, tap[1:]))))
    return controls


def costs(root, seq, arms, controls, out, labels=p.CASES):
    sprint.history.costs(root, seq, arms, list(labels), out, controls)
    for i, key in enumerate(arms):
        arm = seq + "-" + key.removesuffix("-buffered")
        for row in [t for t in out["measurements"] if t["arm"] == arm]:
            folder = root / f"{seq}-{i}" / "files" / row["case"]
            result = p.load(folder / "result.json")
            snap = result["events"][1]
            row.update(save_elapsed_ns=snap["elapsed_ns"], save_to_retire_ns=snap["elapsed_ns"]+row["gap_ns"])
            if key != "A":
                cap = snap["dax"]["capture"]
                segments = p.load(folder / "actions.json")["info"]["writer"]["sources"]["tiny"]
                end = 0
                for start, n, _, slot, offset in segments:
                    p.check(start == end and n > 0 and slot and offset % 4096 == 0, "invalid layout")
                    end += n
                p.check(end == 1024, "incomplete file version")
                row.update(handoff_ns=cap["handoff_ns"], runs=len(segments),
                           **advice(folder, result, key.startswith("handoff-")))


def main(root, dest):
    p.check(not list(root.glob("*/runtime")) and not list(root.glob("*/prepared-caches")), "still active")
    out = defaultdict(list)
    controls = qualify(root, out)
    costs(root, "parent", [SLIM, CANDIDATE, "A"], controls, out)
    costs(root, "reverse", [CANDIDATE, SLIM], controls, out)
    for case in p.CASES:
        group = [r for r in out["measurements"] if r["case"] == case]
        p.check(len(group) == 5 and len({r["graph"] for r in group}) == 1, "unpaired inputs")
    sprint.history.overview(out)
    # Keep the original 20 metrics and unrounded 5% threshold. Only the
    # first series includes AgentENV. Both have a same-series slim control.
    for seq, ref in (("parent", "A"), ("parent", "slim"), ("reverse", "slim")):
        pair = defaultdict(list)
        for name in ("summary", "measurements"):
            pair[name] = [dict(row, arm=seq + "-A") if row["arm"] == seq + "-" + ref else row
                          for row in out[name] if row["arm"] in (seq + "-" + ref, seq + "-handoff")]
        sprint.compare(pair)
        p.check(len(pair["comparison"]) == 20, "missing metrics")
        for row in pair["comparison"]:
            baseline = row.pop("upstream")
            out["comparison"].append(dict(control=ref, control_ns=baseline, **row))
    for summary in out["summary"]:
        rows = [t for t in out["measurements"] if t["arm"] == summary["arm"]]
        for key in ("gap_ns", "save_elapsed_ns", "save_to_retire_ns"):
            values = [t[key] for t in rows]
            summary[key] = median(values)
            summary["sum_" + key] = sum(values)
            summary["max_" + key] = max(values)
    layout = gates(root, out, PLACEMENT, PLACEMENT_RUNNER)
    for control, other in zip(controls.values(), layout.values(), strict=True):
        p.check(set(k for k, v in control["artifacts"].items() if other["artifacts"][k] != v)
                == {"idax-native"}, "different components in layout control")
    extra = defaultdict(list)
    costs(root, "placed", list(PLACEMENT), layout, extra, ["pread", "shuffle"])
    out["layout"] = extra["measurements"]
    for row in out["layout"]:
        p.check(all(t["graph"] == row["graph"] for t in out["measurements"] if t["case"] == row["case"]),
                "layout inputs changed")
    storage = [p.load(f)["storage"] for f in root.glob("*/files/*/result.json")]
    p.check(storage and all(v == storage[0] for v in storage), "comparison spans disks")
    dest.mkdir()
    for key in ("gates", "traces", "flow", "measurements", "summary", "comparison", "layout"):
        dump(dest / (key + ".csv"), out[key])
        print(key, len(out[key]))


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
