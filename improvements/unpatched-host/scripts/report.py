"""Recompute compact tables from the independent H0 and stock L1 batches."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
from statistics import median

from evaluation.workloads.runner.engine import observable
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.metrics import cuts, dump, forks, percentile, quality

from .diagnostics import attribution, audit_ioctls, audit_preparation, diagnostics, restore_diagnosis
from .paired import GRAPHS, REPO, load, validate_cell

PRIMARY = {"seconds": 1.05, "restore_ms": 1.10}
SECONDARY = ("first_p95_ms", "cpu_s", "read_mib", "gib_s")
OTHER = ("write_mib", "peak_gib", "create_ms", "handoff_ms", "ram_mib",
         "action_root_read_mib", "action_root_write_mib", "first_tool_p95_ms", "close_ms", "drain_ms")


def feedback(folder, graph):
    """Validate the original command and response of every action, including failed tasks."""
    actions = defaultdict(list)
    times, digests = {}, []
    for row in map(json.loads, (folder / "feedback.jsonl").read_bytes().splitlines()):
        value = row["actual"]
        check(row["event"] not in times and not value["timed_out"], "duplicate action or timeout")
        times[row["event"]] = value["tool_wall_ns"]
        actions[row["branch"]].append((row["command"], identity(observable(value)), value["exit_code"]))
    for wave in graph["waves"]:
        for path in wave["paths"]:
            goal = [(op["command"], op["expected"], op["status"]) for op in path["ops"] if op["kind"] != "WAIT"]
            check(actions.pop(path["id"], []) == goal, "raw feedback mismatch")
            digests.extend((path["id"], *row) for row in goal)
    check(not actions, "extra responses")
    return times, identity(digests)


def restore_window(paths, origin, samples):
    restored = [e for e in paths if e["kind"] == "FORK"]
    if not restored:
        return {}
    start = origin + min(e["start_ns"] for e in restored)
    end = origin + max(e["end_ns"] for e in restored)
    a = next(x for x in reversed(samples) if x["monotonic_ns"] <= start)
    b = next(x for x in samples if x["monotonic_ns"] >= end)
    return dict(fork_span_ms=(end - start) / 1e6,
                sampled_ms=(b["monotonic_ns"] - a["monotonic_ns"]) / 1e6,
                sampled_cpu_ms=(b["cpu"]["cgroup"]["usage_usec"] - a["cpu"]["cgroup"]["usage_usec"]) / 1e3,
                sampled_major=b["memory_stat"]["pgmajfault"] - a["memory_stat"]["pgmajfault"],
                sampled_file_delta_mib=(b["memory_stat"]["file"] - a["memory_stat"]["file"]) / 2**20)


def timeline(result, graph, folder):
    by_branch = defaultdict(list)
    samples = [json.loads(line) for line in (folder / "monitor/host-timeseries.jsonl").read_bytes().splitlines()]
    for event in result["events"]:
        by_branch[event["branch_id"]].append(event)
    snapshots, retired, released = {}, {}, set()
    for index, wave in enumerate(graph["waves"], 1):
        paths = []
        for path in wave["paths"]:
            name, parent = path["id"], path["parent"]
            steps = by_branch.pop(name)
            enter, = [e for e in steps if e["kind"] in ("START", "FORK")]
            exit_vm, = [e for e in steps if e["kind"] == "RETIRE"]
            retired[name] = exit_vm["end_ns"]
            if parent:
                check(parent not in released and enter["parent_branch_id"] == parent
                      and enter["snapshot_id"] == snapshots[parent] and retired[parent] <= enter["start_ns"],
                      "wrong or still live parent")
            else:
                check(enter["kind"] == "START", "missing cold start")
            if path["save"]:
                save, = [e for e in steps if e["kind"] == "SNAPSHOT"]
                check(save["end_ns"] <= exit_vm["start_ns"], "late save")
                snapshots[name] = save["snapshot_id"]
            waits = [e for e in steps if e["kind"] == "WAIT"]
            for actual, op in zip(waits, (o for o in path["ops"] if o["kind"] == "WAIT"), strict=True):
                check(actual["elapsed_ns"] >= op["ns"] - 1_000_000, "short recorded wait")
            paths.extend(e for e in steps if e["kind"] != "RELEASE")
        for name in wave["release"]:
            release, = [e for e in result["events"] if e["branch_id"] == name and e["kind"] == "RELEASE"]
            check(name not in released and release["snapshot_id"] == snapshots[name]
                  and max(retired.values()) <= release["start_ns"], "release outside barrier")
            released.add(name)
        totals = {}
        for kind in ("START", "FORK", "WAIT", "TOOL", "SCORE", "VERIFY", "SNAPSHOT", "RETIRE"):
            durations = [(e["end_ns"] - e["start_ns"]) / 1e6 for e in paths if e["kind"] == kind]
            totals[kind.lower() + "_sum_ms"] = sum(durations)
            totals[kind.lower() + "_max_ms"] = max(durations, default=None)
        window = restore_window(paths, result["rollout_start_monotonic_ns"], samples)
        yield dict(wave=index, paths=len(wave["paths"]), span_ms=(
            max(e["end_ns"] for e in paths) - min(e["start_ns"] for e in paths)) / 1e6, **totals, **window)
    check(not by_branch and released == snapshots.keys(), "incomplete retirement")


def measure(cell, iteration, graph, mode, cap, lock, tables):
    key = dict(graph=graph, pair=iteration, mode=mode)
    desc = load(REPO / f"evaluation/workloads/graphs/{graph}.json")
    q = quality(desc)
    m = validate_cell(cell, graph, mode, cap, lock)
    folder = cell / "replay" / graph / "C"
    result = load(folder / "result.json")
    times, checksum = feedback(folder, desc)
    check(q["digest"] == m["graph"] and m["calls"] == q["calls"] and m["saves"] == q["saves"],
          "graph mismatch")
    flush = audit_preparation(cell, lock["boot"], lock["build"])
    all_vms = []
    for stage, root, count in (("prepare", cell, 1), ("replay", folder, len(result["evidence"]["vms"]))):
        vms = audit_ioctls(root, mode, count)
        tables["vms"].extend(dict(host="H0", stage=stage, **key, vm=i, **vm) for i, vm in enumerate(vms, 1))
        all_vms.extend(vms)
    tables["waves"].extend(dict(**key, **wave) for wave in timeline(result, desc, folder))
    first = {e["branch_id"]: e for e in result["events"] if "restore_to_first_ns" in e}
    operations = {v["sandbox_id"]: v for v in result["lifecycle"] if v["operation"] == "fork"}
    sandbox = {v["pid"]: v["sandbox_id"] for v in result["evidence"]["vms"]}
    live = {sandbox[x["pid"]]: x for x in map(json.loads, (folder / "host-source.jsonl").read_bytes().splitlines())
            if x["stage"] == "ready"}
    created = {e["branch_id"]: e for e in result["events"] if e["kind"] == "FORK"}
    restores, tools = [], []
    for row in forks(result):
        restores.append(row["restore_ms"])
        create = created[row["branch"]]
        request = operations.pop(create["sandbox_id"])
        device = live[create["sandbox_id"]]
        check(request["snapshot_id"] == create["snapshot_id"] and
              request["executable_ready_ns"] <= create["elapsed_ns"], "fork timing")
        row.update(hints=device["hints"], standard=device["stats"]["standard"],
                   prefault_B=device["stats"]["restore"][1], request_ms=request["restore_request_ns"] / 1e6,
                   reconnect_ms=request["reconnect_ns"] / 1e6,
                   remaining_ms=(create["elapsed_ns"] - request["executable_ready_ns"]) / 1e6)
        e = first.get(row["branch"])
        if e:
            tools.append(times[e["event_id"]] / 1e6)
            row.update(first_event_ms=e["elapsed_ns"] / 1e6, first_tool_ms=tools[-1])
        tables["forks"].append(dict(**key, **row))
    check(not operations and len(restores) == q["forks"], "wrong fork count")
    for cut in cuts(result):
        tables["saves"].append(dict(**key, **{k: cut[k] for k in
            ("branch", "create_ms", "exit_ms", "ram_bytes", "installed_pages", "handoff_ns",
             "freeze_ns", "seal_ns", "ram_publish_ns")}))
    env = load(cell / "end.json")
    start, end = result["rollout_start_monotonic_ns"], result["service_closed_at_ns"]
    check(lock["boot"] == env["boot"] and not env.get("resumed") and
          env["start_ns"] <= env["prepared_ns"] <= start < end <= env["finish_ns"] <= env["released_ns"],
          "clock or boot changed")
    record = dict(**key, first_in_pair=(iteration % 2 == 1) == (mode == "on"),
                  restore_ms=median(restores), forks=len(restores), first_count=len(tools),
                  first_tool_p95_ms=percentile(tools, 0.95), elapsed_ns=result["elapsed_ns"],
                  scores=q["scores"], pruned=q["pruned"], waits_s=q["wait_sum_s"],
                  flush=flush, vms=len(all_vms), private=sum(v["private"] for v in all_vms),
                  standard=sum(v["standard"] for v in all_vms), prefault_B=sum(v["bytes"] for v in all_vms),
                  load1_start=env["loadavg"][0], load1_finish=env["final_load"][0],
                  prepare_s=(env["prepared_ns"] - env["start_ns"]) / 1e9,
                  close_ms=result["service_close_ns"] / 1e6,
                  drain_ms=(end - start - result["elapsed_ns"]) / 1e6,
                  released_ms=(env["released_ns"] - start - result["elapsed_ns"]) / 1e6,
                  image=result["image"]["digest"], graph_digest=m["graph"], feedback_digest=checksum,
                  result_sha256=sha256((folder / "result.json").read_bytes()).hexdigest())
    record.update({k: v for k, v in m.items() if k not in
                   ("graph", "run_id", "arm", "build", "wait", "switches", "reclaim", "durable_flush")})
    return record


def compare(rows, tables):
    for graph in sorted({r["graph"] for r in rows}):
        subset = [r for r in rows if r["graph"] == graph]
        check(len({(r["image"], r["graph_digest"], r["feedback_digest"]) for r in subset}) == 1,
              "different image or graph")
        for metric in (*PRIMARY, *SECONDARY, *OTHER):
            pairs = []
            for index in sorted({r["pair"] for r in subset}):
                a, b = [r for r in subset if r["pair"] == index]
                check(a["mode"] != b["mode"] and a["first_in_pair"] and not b["first_in_pair"], "pair order")
                on, off = (a[metric], b[metric]) if a["mode"] == "on" else (b[metric], a[metric])
                pairs.append(dict(graph=graph, metric=metric, pair=index, first=a["mode"], on=on, off=off,
                                  delta=off - on, ratio=off / on if on else None))
            tables["pairs"].extend(pairs)
            ratios = [p["ratio"] for p in pairs if p["ratio"] is not None]
            summary = dict(graph=graph, metric=metric, n=len(pairs), ratios=len(ratios),
                           **{k + "_median": median(p[k] for p in pairs) for k in ("on", "off", "delta")})
            if ratios:
                summary.update(median=median(ratios), low=min(ratios), high=max(ratios),
                               increased=sum(r > 1 for r in ratios))
                for first in ("on", "off"):
                    group = [p["ratio"] for p in pairs if p["first"] == first and p["ratio"] is not None]
                    summary[first + "_first"] = median(group) if group else None
            if metric in PRIMARY or metric in SECONDARY:
                threshold = PRIMARY.get(metric, 1.1)
                above = sum(r > threshold for r in ratios)
                status = "incomplete"
                if len(ratios) == 6:
                    if metric in PRIMARY:
                        status = "pass" if not above else "over" if above == 6 else "mixed"
                    else:
                        status = "over" if median(ratios) > threshold else "pass"
                summary.update(limit=threshold, above=above, status=status)
            tables["summary"].append(summary)


def inputs(root, lock, tables):
    base = root / "meta"
    for host, probe in (("H0", load(base / "h0.json")), ("H2", load(root / "l1d/probe.json"))):
        check(probe["api"] == 12 and probe["readonly"] and probe["prefault"] and probe["ublk"]
              and probe["ept"] == "Y" and {"memory", "cpu", "io"} <= set(probe["controllers"])
              and (probe["probe_errno"] == 25 if host == "H2" else
                   probe["probe_errno"] == 0 and probe["boot"] == lock["boot"]), "kernel capabilities")
        tables["hosts"].append(dict(host=host, **(probe | {"controllers": " ".join(probe["controllers"])})))
    checksums = dict(lock["artifacts"], host_config=lock["config"], scripts=identity(lock["scripts"]),
                     schedule_lock=sha256((root / "formal/lock.json").read_bytes()).hexdigest())
    for name in ("sources.sha256", "stock.sha256"):
        for row in (base / name).read_text().splitlines():
            digest, path = row.split(maxsplit=1)
            if not Path(path).name.startswith("stock."):
                checksums[Path(path).name] = digest
    for name in ("config", "modules", "version"):
        check(checksums[name] == sha256((root / "l1d" / name).read_bytes()).hexdigest(), "L1 receipt")
    check(checksums["config"] == checksums["final.config"], "L1 effective configuration changed")
    tables["inputs"].extend(dict(name=k, sha256=v) for k, v in sorted(checksums.items()))


def report(root, dest, partial=False):
    tables = defaultdict(list)
    batch = root / "formal"
    lock = load(batch / "lock.json")
    inputs(root, lock, tables)
    diagnostics(root, lock, tables)
    attribution(root, lock, tables)
    restore_diagnosis(root, lock, tables)
    schedule = [[i, g, m, cap] for i in range(1, 7) for g, cap in GRAPHS.items()
                for m in (("on", "off") if i % 2 else ("off", "on"))]
    check(lock["schedule"] == schedule, "unexpected schedule")
    prev = 0
    for i, graph, mode, cap in schedule:
        cell = batch / f"{i}-{graph}-{mode}"
        if partial and not (cell / "end.json").exists():
            break
        env = load(cell / "end.json")
        check(prev <= env["start_ns"], "overlapping batches")
        prev = env["released_ns"]
        tables["cells"].append(measure(cell, i, graph, mode, cap, lock, tables))
    compare(tables["cells"][:len(tables["cells"]) // 2 * 2], tables)
    dest.mkdir(exist_ok=False)
    for name, rows in tables.items():
        dump(dest / (name + ".csv"), rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("dest", type=Path)
    parser.add_argument("--partial", action="store_true", help="preview the completed prefix only")
    args = parser.parse_args()
    report(args.root, args.dest, args.partial)
