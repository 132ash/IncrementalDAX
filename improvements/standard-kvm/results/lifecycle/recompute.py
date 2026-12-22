"""Recheck the three mechanisms separately, then validate every zero-wait cost sample."""
from collections import defaultdict
from importlib import import_module
from pathlib import Path
from statistics import pstdev
import sys

from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.vm.damon import check_rcu

from . import disk

prior = import_module("improvements.standard-kvm.results.parent.recompute")
sprint = prior.sprint
p = sprint.p
H, R, W = "handoff-buffered", "handoff-expedited-buffered", "wake-expedited-buffered"
BASE = prior.BUILDS[H]
WAKE = "83b89b9a993dbbed6d71ffa387da8b0dfbfc765fa345efb36486eabffc2c8c33"
EARLY = "8c808fdcb1a856c45033a340a6d57bf6aa8dcbe3eb92de6eb8c9665b1a51b3c8"
FINAL = "ac67e7e13583d4b418bc1c8d3577fc83b08cab572bbf47d5c89cafecf49bf757"


def guest(result, key):
    expedited = key in (R, W)
    samples = list(result["guest_capabilities"])
    for e in result["events"]:
        samples += [e[f] for f in ("guest_capabilities", "exit_guest_capabilities") if f in e]
    for sample in samples:
        check_rcu(sample, expedited)
    p.check({s["sandbox_id"] for s in samples} == {v["sandbox_id"] for v in result["evidence"]["vms"]},
            "incomplete guest checks")


def gates(root, tables):
    locks = {}
    graphs = {}
    for key in (H, R, W):
        cell = root / key
        proof = p.validate_screen(root, key)
        locks[key] = lock = p.load(cell / "lock.json")
        p.check(sprint.scripts(lock) == (FINAL if key == W else EARLY)
                and lock["build"] == (WAKE if key == W else BASE)
                and lock.get("guest_expedited", False) is (key in (R, W)), "wrong screen")
        for label in ("gate", "ept1"):
            folder = cell / "files" / label
            r = p.load(folder / "result.json")
            p.check(graphs.setdefault(label, r["graph_id"]) == r["graph_id"], "different gate graphs")
            guest(r, key)
            snap, = [e for e in r["events"] if e["kind"] == "SNAPSHOT" and e["branch_id"] == "writer"]
            tables["gates"].append(dict(arm=key, case=label, build=lock["build"], graph=r["graph_id"],
                private=sum(t["external_private"] for t in proof["ioctls"]),
                lost=sum(t["lost"] for t in proof["ioctls"]), start_ns=r["events"][0]["elapsed_ns"],
                writer_create_ns=snap["create_ns"], freeze_ioctl_ns=snap["dax"]["capture"]["stages"]["freeze_ioctl_ns"],
                **prior.advice(folder, r, True)))
    p.check(locks[R] == dict(locks[H], guest_expedited=True), "different RCU control")
    left, right = (locks[k]["artifacts"] for k in (R, W))
    p.check(left.keys() == right.keys() and {f for f in left if left[f] != right[f]} == {"server"},
            "unexpected build change")
    return locks


def conversion(cell, key):
    c = p.load(cell / "conversion.json")
    writes = c["writeback"]
    p.check(c["elapsed_ns"] > 0 and len(writes) == int(key == W)
            and all(t["layers"] == t["submitted"] > 0 and t["ns"] >= 0 for t in writes), "layer writeback")
    return dict(prepare_ns=c["elapsed_ns"], submit_ns=sum(t["ns"] for t in writes),
                layers=sum(t["submitted"] for t in writes))


def compare(tables, series, old, new):
    subset = defaultdict(list)
    for table in ("summary", "measurements"):
        for row in tables[table]:
            if row["arm"] == series + "-" + old:
                subset[table].append(dict(row, arm=series + "-A"))
            elif row["arm"] == series + "-" + new:
                subset[table].append(row)
    sprint.compare(subset)
    p.check(len(subset["comparison"]) == 20, "missing guard")
    for row in subset["comparison"]:
        tables["comparison"].append(dict(control=old, control_ns=row.pop("upstream"), **row))


def costs(root, tables, locks, series, arms, labels, graphs):
    schedule = p.load(root / (series + ".json"))
    p.check(schedule["arms"] == arms and schedule["labels"] == list(labels), "cost order")
    for i, key in enumerate(arms):
        cell = root / f"{series}-{i}"
        lock = schedule["locks"][key]
        p.check(lock == p.load(cell / "lock.json") and lock["boot"] == locks[H]["boot"]
                and lock["fixture"] == locks[H]["fixture"], "mixed inputs")
        if key != "A":
            p.check(lock == dict(locks[key], scripts=lock["scripts"]) and sprint.scripts(lock) == FINAL,
                    "unexpected installation or changed runner")
        else:
            p.check(lock["build"] == p.UPSTREAM, "wrong AgentENV")
        name = series + "-" + key.removesuffix("-buffered")
        for label in labels:
            arm = "A" if key == "A" else "C"
            row = sprint.history.summarize(cell, arm, name, label, lock, tables, series)
            p.check(graphs.setdefault(label, row["graph"]) == row["graph"], "changed file graph")
            folder = cell / "files" / label
            r = p.load(folder / "result.json")
            evict = p.load(folder / "pre-run-backing-residency.json")
            p.check(evict["status"] == "PASS" and evict["run_id"] == r["run_id"]
                    and evict["resident_bytes"] == 0, "residency")
            row.update(evict_ns=evict["checked_ns"] - evict["started_ns"],
                       writer_request_ns=tables["forks"][-3]["request_ns"])
            p.check(tables["forks"][-3]["branch"] == "writer", "unexpected fork order")
            if key != "A":
                guest(r, key)
                segments = p.load(folder / "actions.json")["info"]["writer"]["sources"]["tiny"]
                end = 0
                for start, pages, _, slot, offset in segments:
                    p.check(start == end and pages > 0 and slot and offset % 4096 == 0, "invalid layout")
                    end += pages
                p.check(end == 1024, "incomplete file version")
                row.update(runs=len(segments), **prior.advice(folder, r, True))
                stages = tables["saves"][-1]
                p.check(stages["branch"] == "writer", "missing incremental snapshot")
                row.update(freeze_ioctl_ns=stages["freeze_ioctl_ns"], writer_prepare_ns=stages["prepare_ns"])
                if label == labels[0]:
                    tables["preparation"].append(dict(arm=name, **conversion(cell, key),
                        evict_ns=row["evict_ns"], start_ns=row["start_ns"],
                        first_graph_ns=row["elapsed_ns"]))


def block_diagnostics(root, tables, locks):
    graphs = {}
    for name, key in (("disk", H), ("disknew", W), ("preadrcu", R), ("preadwake", W)):
        cell = root / name
        lock = p.load(cell / "lock.json")
        p.check(lock == dict(locks[key], scripts=lock["scripts"]), "diagnostic deployment")
        for label in (("write", "random") if name.startswith("disk") else ("pread",)):
            _, r = p.audit(cell, "C", 0, label, lock)
            p.check(graphs.setdefault(label, r["graph_id"]) == r["graph_id"], "disk graph drift")
            if name != "disk":
                guest(r, key)
            folder = cell / "files" / label
            for row in disk.summarize(folder):
                tables["disk"].append(dict(arm=key, case=label, **row))


def writer_diagnostics(root, tables, locks):
    # These are explicitly instrumented samples and never enter cost totals.
    graphs = {}
    for name, key in (("timeline", H), ("timelinenew", W)):
        cell = root / name
        lock = p.load(cell / "lock.json")
        p.check(lock == dict(locks[key], scripts=lock["scripts"]), "wrong timeline deployment")
        for label in ("pread", "write"):
            folder = cell / "files" / label
            r = p.load(folder / "result.json")
            extra = {"IDAX_FORK_TIMELINE": str(folder / "fork-timeline.jsonl")}
            p.common(folder, r, lock, "off", extra=extra)
            p.after.readback(cell, folder, lock)
            guest(r, key)
            graph = p.load(folder / "graph.json")
            p.check(graphs.setdefault(label, r["graph_id"]) == p.graph_id(graph) == r["graph_id"]
                    and r["status"] == "PASS" and r["service_cleanup"]["verified"]
                    and p.load(folder / "request.json")["case"]["trace_fork"] is True, "timeline drift")
            p.verify_events(graph, r)
            event, = [e for e in r["events"] if e["kind"] == "FORK" and e["branch_id"] == "writer"]
            life, = [e for e in r["lifecycle"] if e["operation"] == "fork" and e["sandbox_id"] == event["sandbox_id"]]
            start = r["rollout_start_monotonic_ns"] + event["start_ns"]
            rows = [q for q in p.report.jsonlines(folder / "fork-timeline.jsonl")
                    if start <= q["start_ns"] <= q["end_ns"] <= start + event["elapsed_ns"]]
            events = {q["event"]: q for q in rows}
            p.check(len(events) == len(rows) and events["child_restore_windows"]["budget_bytes"] == 131072,
                    "duplicate or absent restore window")
            spans = ("child_storage_broker", "broker_clone_bundle", "child_fc_launch", "child_load_snapshot",
                     "child_bind_sources", "child_restore_windows", "child_resume_vsock_thaw",
                     "broker_vsock_connect", "child_envd_ready")
            tables["timeline"].append(dict(arm=key, case=label, fork_ns=event["elapsed_ns"],
                request_ns=life["restore_request_ns"], native_ready_ns=events["broker_native_ready"]["native_ready_ns"],
                attempts=events["broker_vsock_connect"]["attempts"],
                **{k + "_ns": events[k]["end_ns"] - events[k]["start_ns"] for k in spans}))


def main(root, dest):
    p.check(not list(root.glob("*/runtime")) and not list(root.glob("*/prepared-caches")), "unfinished")
    tables = defaultdict(list)
    locks = gates(root, tables)
    block_diagnostics(root, tables, locks)
    writer_diagnostics(root, tables, locks)
    graphs = {}
    costs(root, tables, locks, "cold", [H, R, W, "A"], p.CASES, graphs)
    costs(root, tables, locks, "back", [W, R, H], p.CASES, graphs)
    sprint.history.overview(tables)
    for series, ref, arm in (("cold", "handoff", "handoff-expedited"),
                             ("cold", "handoff-expedited", "wake-expedited"),
                             ("cold", "handoff", "wake-expedited"), ("cold", "A", "wake-expedited"),
                             ("back", "handoff", "handoff-expedited"),
                             ("back", "handoff-expedited", "wake-expedited"),
                             ("back", "handoff", "wake-expedited")):
        compare(tables, series, ref, arm)
    for row in tables["summary"]:
        values = [t for t in tables["measurements"] if t["arm"] == row["arm"]]
        for metric in ("start_ns", "gap_ns", "fork_writer_ns", "writer_request_ns", "save_writer_ns", "elapsed_ns"):
            times = [v[metric] for v in values]
            row.update({func.__name__ + "_" + metric: func(times) for func in (min, max, sum, pstdev)})
        row["post_start_ns"] = row["sum_elapsed_ns"] - row["sum_start_ns"]
    for row in tables["boot"]:
        t, = [v for v in tables["measurements"] if v["arm"] == row["arm"] and v["case"] == row["case"]]
        t["first_vmm_sample_ns"] = row["first_sample_ns"]
    storage = [p.load(path)["storage"] for path in root.glob("*/files/*/result.json")]
    p.check(storage and all(s == storage[0] for s in storage), "different storage")
    dest.mkdir()
    for name in ("disk", "timeline", "gates", "preparation", "measurements", "summary", "comparison"):
        dump(dest / (name + ".csv"), tables[name])
        print(name, len(tables[name]))


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
