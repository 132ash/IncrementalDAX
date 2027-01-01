"""Common graph, checkpoint and guest I/O measurements from a validated receipt."""
import csv
from collections import defaultdict
from math import ceil
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.engine import validate
from evaluation.workloads.common.replay import pipeline

G = 2**30
M = 2**20


def percentile(seq, q):
    return sorted(seq)[ceil(q * len(seq)) - 1] if seq else None


def dump(path, rows):
    if not rows:
        return
    keys = dict.fromkeys(key for row in rows for key in row)
    with path.open("w", newline="") as out:
        table = csv.DictWriter(out, fieldnames=keys, lineterminator="\n")
        table.writeheader()
        for row in rows:
            table.writerow({k: round(v, 6) if isinstance(v, float) else v for k, v in row.items()})


def blocks(e, kind):
    check(e["before"]["diskseq"] == e["after"]["diskseq"], "different disk")
    key = kind + "_sectors"
    return (e["after"][key] - e["before"][key]) * 512


def quality(graph):
    depth = validate(graph)
    waves = graph["waves"]
    paths = [p for w in waves for p in w["paths"]]
    ops = [o for p in paths for o in p["ops"]]
    decisions = [t for p in paths for t in p.get("cached_turns", ())]
    hits = [t for t in decisions if t["hit"]]
    return dict(
        task=graph["task"],
        strategy=graph["strategy"],
        digest=graph["digest"],
        depth=depth,
        frontier=" ".join(str(len(w["paths"])) for w in waves),
        saves=sum(bool(p["save"]) for p in paths),
        forks=sum(bool(p["parent"]) for p in paths),
        calls=sum(o["kind"] == "TOOL" for o in ops),
        model_turns=sum(o["kind"] == "WAIT" for o in ops) + sum("request_id" in t for t in decisions),
        scores=sum(o["kind"] == "SCORE" for o in ops),
        wait_sum_s=(sum(o.get("ns", 0) for o in ops) + sum(t["ns"] for t in decisions)) / 1e9,
        pruned=sum(p.get("decision") == "prune" for p in paths),
        cache_hits=len(hits),
        across_batches=sum(
            bool(t["hit"])
            for w in waves
            if w.get("batch", 0)
            for p in w["paths"]
            for t in p["cached_turns"]
        ),
        evicted=sum(bool(p.get("evicted")) for p in paths),
        recomputed=sum("recompute" in o for o in ops),
    )


def sources(ev):
    return (ev.get("post_exit") or {}).get("sources", [])


def metrics(receipt):
    check(receipt["service_cleanup"]["verified"] and receipt["status"] == "PASS", "unverified result")
    check(
        receipt["pre_run_backing_resident_bytes"] == 0
        and not receipt["effective"]["ksm"]
        and receipt["effective"]["damon"]
        and receipt["effective"]["body_direct_io"]
        and receipt["effective"]["free_page_reporting"]
        and not receipt["effective"]["allow_internet_access"],
        "preflight differs",
    )
    events = receipt["events"]
    check(all("release_cache" not in e and "release_restored" not in e for e in events),
          "diagnostic release audit is not a timing run")
    saves = [e for e in events if e["kind"] == "SNAPSHOT"]
    checks = [e for e in events if e["kind"] == "VERIFY"]
    tools = [e for e in events if e["kind"] == "TOOL"]
    hashes = {e["branch_id"]: e["feedback_id"] for e in events if e["kind"] == "ARTIFACT"}
    passed = [e for e in checks if e["passed"]]
    patches = {hashes[e["branch_id"]] for e in passed}
    creates = [e["create_ns"] / 1e6 for e in saves]
    first = [e["restore_to_first_ns"] / 1e6 for e in tools if "restore_to_first_ns" in e]
    seconds = receipt["elapsed_ns"] / 1e9
    io = receipt["io_delta"]
    dax = [e["dax"]["capture"] for e in saves if "dax" in e]
    sources_at_exit = [s for e in events for s in sources(e)]
    return dict(
        run_id=receipt["run_id"],
        graph=receipt.get("graph_id"),
        arm=receipt["variant"],
        build=receipt["build_id"],
        wait=receipt.get("wait"),
        cap_gib=int(receipt["memory_limits"]["memory.max"]) / G
        if receipt.get("memory_limits")
        else None,
        reclaim=receipt.get("reclaim"),
        switches=" ".join(f"{k}={v}" for k, v in sorted(receipt.get("switches", {}).items())),
        durable_flush=receipt["durable_flush"],
        calls=len(tools),
        ends=len(checks),
        passed=len(passed),
        distinct_patches=len(patches),
        passes_h=len(passed) * 3600 / seconds,
        live=receipt["peak_live"],
        held=receipt.get("peak_snapshots"),
        depth=receipt.get("depth"),
        seconds=seconds,
        peak_gib=receipt["memory_peak_bytes"] / G,
        avg_gib=receipt["memory_gib_seconds"] / seconds,
        gib_s=receipt["memory_gib_seconds"],
        cpu_s=receipt["host_total_cpu"]["usage_usec"] / 1e6,
        read_mib=io.get("rbytes", 0) / M,
        write_mib=io.get("wbytes", 0) / M,
        tool_root_read_mib=sum(blocks(e, "read") for e in tools) / M,
        tool_root_write_mib=sum(blocks(e, "write") for e in tools) / M,
        action_root_read_mib=sum(blocks(e, "read") for e in events if "before" in e) / M,
        action_root_write_mib=sum(blocks(e, "write") for e in events if "before" in e) / M,
        major=receipt.get("major_faults"),
        cap_hits=receipt.get("cg_events", {}).get("max"),
        oom=receipt.get("cg_events", {}).get("oom"),
        oom_kill=receipt.get("cg_events", {}).get("oom_kill"),
        **receipt.get("pressure", {}),
        saves=len(creates),
        create_ms=sum(creates),
        p95_ms=percentile(creates, 0.95),
        max_ms=max(creates, default=None),
        first_p50_ms=percentile(first, 0.5),
        first_p95_ms=percentile(first, 0.95),
        handoff_ms=sum(c["handoff_ns"] for c in dax) / 1e6 if dax else None,
        ram_mib=sum(e["ram_layers"][-1]["size"] for e in saves) / M,
        advised_drop_mib=sum(s["decrease_pages"] for s in sources_at_exit) / 256
        if dax and all(s["decrease_pages"] is not None for s in sources_at_exit)
        else None,
        barrier_ms=sum((e.get("post_exit") or {}).get("elapsed_ns", 0) for e in events) / 1e6
        if dax
        else None,
    )


def cuts(receipt):
    events = receipt["events"]
    exits = {e["branch_id"]: e["exit_ns"] / 1e6 for e in events if e["kind"] == "RETIRE"}
    for e in events:
        if e["kind"] != "SNAPSHOT":
            continue
        cap = e.get("dax", {}).get("capture", {})
        ss = sources(e)
        stages = cap.get("stages", {})
        queries = stages.get("ranges_calls", 0)
        installed = cap.get("installed_pages", 0)

        def pages(stage):
            if not cap or any(not x[stage] for x in ss):
                return None
            return sum(x[stage]["resident"] for x in ss)

        yield dict(
            branch=e["branch_id"],
            create_ms=e["create_ns"] / 1e6,
            exit_ms=exits[e["branch_id"]],
            ram_bytes=e["ram_layers"][-1]["size"],
            ram_file_pages=(e.get("ram_residency", [None])[-1] or {}).get("resident"),
            version_pages=e.get("version_pages"),
            full_version_pages=e.get("full_version_pages"),
            capture_records=e.get("capture_records"),
            source_before_pages=pages("before"),
            source_after_pages=pages("after"),
            eligible=sum(x["eligible_pages"] for x in ss) if cap else None,
            barrier_ns=(e.get("post_exit") or {}).get("elapsed_ns"),
            query_us=stages["ranges_ioctl_ns"] / queries / 1000 if queries else None,
            handoff_us_per_page=cap["handoff_ns"] / installed / 1000 if installed else None,
            **{
                k: cap.get(k)
                for k in (
                    "sealed_bytes",
                    "installed_pages",
                    "base_installed_pages",
                    "incremental_installed_pages",
                    "handoff_ns",
                    "visited_inodes",
                    "candidate_pages",
                    "handoff_deferred",
                    "seal_ns",
                )
            },
            **cap.get("stages", {}),
            **e.get("timing", {}),
        )


def forks(receipt):
    events = receipt["events"]
    saves = {e["branch_id"]: e for e in events if e["kind"] == "SNAPSHOT"}
    parents = {e["branch_id"]: e["parent_branch_id"] for e in events if e["kind"] == "FORK"}
    first = {e["branch_id"]: e for e in events if "restore_to_first_ns" in e}
    for e in events:
        if e["kind"] != "FORK":
            continue
        parent = e["parent_branch_id"]
        depth, ancestor = 1, parent
        while ancestor in parents:
            ancestor = parents[ancestor]
            depth += 1
        f = first.get(e["branch_id"])
        src = (e.get("residency") or {}).get("sources", [])
        yield dict(
            branch=e["branch_id"],
            parent=parent,
            depth=depth,
            idle_s=(e["start_ns"] - saves[parent]["end_ns"]) / 1e9,
            restore_ms=e["elapsed_ns"] / 1e6,
            first_ms=f["restore_to_first_ns"] / 1e6 if f else None,
            first_read_bytes=blocks(f, "read") if f else None,
            first_write_bytes=blocks(f, "write") if f else None,
            restored_pages=sum(x["before"]["resident"] for x in src)
            if src and all(x["before"] for x in src)
            else None,
        )


def _rollout_barriers(graph, events):
    """No terminal check or save may influence the current PaTR generation."""
    source = graph["source"] if graph.get("strategy") == "rollout-single" else graph
    if source.get("strategy") != "rollout-patr":
        return
    from evaluation.workloads.common.sampling.flash import MAVEN_SCHEDULE, FOUR_WAY
    frontier = source.get("schedule") in (MAVEN_SCHEDULE, *FOUR_WAY)
    by_branch = defaultdict(list)
    for event in events:
        if (event["kind"] in ("SCORE", "ARTIFACT", "VERIFY", "SNAPSHOT", "RETIRE")
                or frontier and event["kind"] in ("TOOL", "WAIT", "START", "FORK")):
            check(type(event.get("start_ns")) is int and type(event.get("end_ns")) is int
                  and 0 <= event["start_ns"] <= event["end_ns"], "missing PaTR event timing")
            by_branch[event["branch_id"]].append(event)
    for wave in graph["waves"]:
        rows = [e for p in wave["paths"] for e in by_branch[p["id"]]]
        scores = [e["end_ns"] for e in rows if e["kind"] == "SCORE"]
        verdicts = [e for e in rows if e["kind"] in ("ARTIFACT", "VERIFY")]
        closing = [e["start_ns"] for e in rows if e["kind"] in ("SNAPSHOT", "RETIRE")]
        if frontier:
            check(not scores, "unregistered PaTR scoring")
            # An immediate submission can have no TOOL or WAIT in a frozen graph.
            barrier = max((e["end_ns"] for e in rows if e["kind"] in ("TOOL", "WAIT", "START", "FORK")),
                          default=0)
        else:
            check(len(scores) == len(wave["paths"]), "PaTR verdict before score barrier")
            barrier = max(scores)
        check(all(e["start_ns"] >= barrier for e in verdicts), "PaTR verdict before score barrier")
        done = max([barrier, *(e["end_ns"] for e in verdicts)])
        check(all(t >= done for t in closing), "PaTR save or retirement before verdicts")


def verify_events(graph, receipt, *, page_trace=False, folder=None):
    """Compare per-path receipts without imposing a total order on concurrent branches."""
    ops = defaultdict(list)
    for e in receipt["events"]:
        if e["kind"] in ("WAIT", "TOOL", "SCORE", "VERIFY", "ARTIFACT"):
            ops[e["branch_id"]].append(e)
        if page_trace:
            if e["kind"] == "TOOL":
                check("pages" in e, "missing diagnostic tool")
        else:
            check("pages" not in e and "mapping" not in e, "instrumented performance cell")
    for wave in graph["waves"]:
        for path in wave["paths"]:
            events = ops.pop(path["id"], [])
            expected = path["ops"]
            if pipeline.applies(graph.get("digest")) and len(events) == len(expected):
                expected = [pipeline.matched(graph, op, e, receipt=receipt, folder=folder)
                            for op, e in zip(expected, events)]
            check([(e["kind"], e.get("feedback_id"), e.get("exit_code")) for e in events]
                  == [(o["kind"], o.get("replay_expected", o.get("expected")), o.get("status")) for o in expected],
                  "off-graph feedback for " + path["id"])
    check(not ops, "extra branch")
    _rollout_barriers(graph, receipt["events"])
