"""Qualify one standard-KVM cell from private receipts, including after cleanup."""
from copy import deepcopy
from hashlib import sha256
from importlib import import_module
from pathlib import Path

from evaluation.checkpoint.report import check_path
from evaluation.file_io.refault import ORDERS
from evaluation.workloads import xarray
from evaluation.workloads.inputs import workload
from evaluation.workloads.runner.audit import check_policy, readbacks
from evaluation.workloads.runner.engine import graph_id
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import metrics, quality, verify_events
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.run import GRAPHS, first_tools, read_graph
from evaluation.workloads.runner.vm.dax_evidence import validate_dax
from evaluation.workloads.runner.vm.ram import audit_ram

paired = import_module("improvements.unpatched-host.scripts.paired")
diag = import_module("improvements.unpatched-host.scripts.diagnostics")
report = import_module("improvements.unpatched-host.scripts.report")
load = paired.load
GRAPHS_K = ("xarray-bpo", "ruff-bpo")
BUDGET = 131072
PREFIX = {"first": "xarray-bpo", "readers": "xarray-bpo", "ruff-first": "ruff-bpo"}


def schedule():
    for group, rounds in (("K0", 1), ("K", 3)):
        for n in range(1, rounds + 1):
            for order in ORDERS:
                yield [f"{group}-{order}-{n}", group, order, n]
    for n in range(1, 4):
        for graph in GRAPHS_K[::1 if n % 2 else -1]:
            yield [f"K-{graph.split('-')[0]}-{n}", "K", graph, n]
    yield ["first", "K", "first", 1]


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def desc(label):
    graph = read_graph(GRAPHS / (PREFIX.get(label, label) + ".json"))
    return first_tools(graph) if label in PREFIX else graph


def location(cell, label):
    if label in ORDERS:
        return cell / "files" / label
    return cell / "replay" / PREFIX.get(label, label) / "C"


def application(folder, result, graph):
    verify_events(graph, result)
    raw = xarray.expand(xarray.matched(graph, result["events"])) if graph["task"] == "xarray" else graph
    times, digest = report.feedback(folder, raw)
    m = quality(graph)
    check(result["graph_id"] == graph["digest"] and len(times) >= m["calls"]
          and result["wait"] == "zero", "application point")
    # The original graph remains frozen. Only the expected delay for the
    # historical timing auditor changes under the explicitly selected zero policy.
    timing = deepcopy(graph)
    for wave in timing["waves"]:
        for path in wave["paths"]:
            for op in path["ops"]:
                if op["kind"] == "WAIT":
                    op["ns"] = 0
    waves = list(report.timeline(result, timing, folder))
    check(sum(w["paths"] for w in waves) == m["forks"] + 1, "different topology")
    branches = {v["sandbox_id"]: v for v in result["evidence"]["vms"]}
    audit_ram(result["events"], branches, waves=True)
    return waves, digest


def common(folder, result, lock, mode, *, extra=None, trace=None, stale=False):
    m = metrics(result)
    check(m["arm"] == "C" and m["build"] == lock["build"] and m["durable_flush"] is True
          and m["cap_gib"] == 30.5 and result["memory_limits"]["memory.swap.max"] == "0"
          and not result["memory_events"]["oom"] and not result["memory_events"]["oom_kill"]
          and not result["service_cleanup"]["forced_stop"] and not result["reclaim"]
          and not result.get("source_trace") and not (folder / "source-trace").exists(), "configuration")
    check_policy(result, "C", extra=extra)
    flags = list(readbacks(result))
    check(flags and all(x["demand_batch"] == "Y" for x in flags), "demand batching")
    for e in result["events"]:
        if e["kind"] in ("FORK", "SNAPSHOT"):
            check("upper_versions" in e, "missing writable generation")
        if e["kind"] == "SNAPSHOT":
            check("prior_upper_versions" in e and e["dax"]["capture"]["handoff_enabled"], "save policy")
    validate_dax(result["events"], result["backend"], fair=True)
    validate_audit(result, load(folder / "ram-verified.json"))
    vms = result["evidence"]["vms"]
    check(all(v["vcpu"] == 2 and v["memory_mib"] == 8192 for v in vms), "guest shape")
    records = paired.check_vms(folder, mode, len(vms))
    check(set(records) == {v["pid"] for v in vms}, "wrong VMM readbacks")
    rows = diag.audit_ioctls(folder, mode, len(vms), trace, stale)
    check(mode == "off" or sum(v["hint"] for v in rows) > 0, "missing hints")
    check(all(v["budget_B"] == BUDGET for v in rows if not v["cold"]), "restore budget")
    return m, rows


def timing(folder, result, order, lock):
    graph = load(folder / "graph.json")
    check(graph["digest"] == graph_id(graph) == result["graph_id"] and graph["phase"] == "time-" + order
          and graph["inputs"]["fixture"] == lock["fixture"] and "file_rq.ko" not in graph["inputs"],
          "timing graph")
    check_path(result["events"], graph)
    verify_events(graph, result)
    data = load(folder / "actions.json")["info"]
    early = load(folder / "timing.json")
    check(data["writer"]["write"]["bytes"] == 4096 and set(data) == {"base", "writer", "left", "right"},
          "incomplete timing")
    for name, row in data.items():
        check(row["state"]["flags"]["count_writes"] == "N"
              and row["state"]["ram"] == ("base" if name == "base" else "page"), "timing state")
    for side in ("left", "right"):
        item = data[side]
        check(early[side] == {k: v for k, v in item.items() if k != "state"}, "timing changed")
        window = item["read"]
        check(window["hashes"] == graph["hashes"]["tiny/page"]["hashes"]
              and item["after"] == list(range(1024)) and 0 < window["first_ns"] <= window["elapsed_ns"]
              and window["total_ns"] >= sum(window[k] for k in ("open_ns", "map_ns", "elapsed_ns", "close_ns"))
              and bool(window["map_ns"]) == (order == "mmap"), "wrong timing")
    check(data["right"]["before"] == list(range(1024)), "nonresident right")
    return data


def qualify(cell, group, label, lock, *, fork_trace=False):
    check(group in ("K", "K0", "B", "O"), "unknown KVM group")
    mode = "on" if group == "K" else "off"
    folder = location(cell, label)
    result = load(folder / "result.json")
    task = "django" if label in ORDERS else desc(label)["task"]
    diagnostic = label in PREFIX
    check(not fork_trace or label == "ruff-bpo", "unexpected full graph diagnostic")
    timeline = fork_trace or (diagnostic and label != "readers")
    expected = workload(task)
    check(not result["switches"] and result["image"]["digest"] == expected["spec"]["image"]["digest"]
          and result["input_digest"] == expected["input_digest"], "input mismatch")
    check(load(cell / "target.json")["host_source"] == mode, "mode")
    extra = {"IDAX_FORK_TIMELINE": str(folder / "fork-timeline.jsonl")} if timeline else None
    check((folder / "fork-timeline.jsonl").exists() == timeline, "trace status")
    if not diagnostic:
        check(not list(cell.glob("*-trace.json")), "trace in timing")
    flush = diag.audit_preparation(cell, lock["boot"], lock["build"])
    trace = lambda name: load(cell / (name + "-trace.json")) if diagnostic else None
    prep = diag.audit_ioctls(cell, mode, 1, trace("prepare"))
    m, rows = common(folder, result, lock, mode, extra=extra, trace=trace("replay"))
    if label in ORDERS:
        timing(folder, result, label, lock)
    else:
        application(folder, result, desc(label))
    return result, m, prep + rows, flush
