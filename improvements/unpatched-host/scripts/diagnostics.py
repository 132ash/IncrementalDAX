"""Reconcile the independent syscall trace, version records and per-offset sharing."""
from collections import defaultdict
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path

from evaluation.checkpoint.probes.records import PAGE, RECORD, archive, reread
from evaluation.checkpoint.probes.state import State
from evaluation.checkpoint.report import check_path
from evaluation.file_io.account import classify, demand, events, pages, requests
from evaluation.file_io.refault import ORDERS
from evaluation.workloads.runner.audit import check_policy
from evaluation.workloads.runner.engine import graph_id
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import metrics, verify_events
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.vm.dax_evidence import validate_dax

from .paired import check_vms, load


def audit_ioctls(folder, mode, count, trace=None, stale=False):
    vms = check_vms(folder, mode, count)
    external = {} if trace is None else trace["counts"].copy()
    if trace is not None:
        check(trace["rc"] == 0 and trace["written"] == trace["entries"] ==
              sum(sum(entry.values()) for entry in external.values()), "missing ioctl records")
    rows = []
    for vm in vms.values():
        stats = vm["stats"]
        ops = stats["private"]
        ksm = vm["ksm"]
        check(ksm["ksm_merge_any"] == "no" and not int(ksm["ksm_merging_pages"]), "KSM in VMM")
        if trace is not None:
            seen = external.pop(str(vm["pid"]), {})
            check((seen.get("4028aee1", 0), seen.get("c040aed5", 0)) ==
                  (sum(ops), stats["standard"]), "ioctl attempts differ from VMM")
        rows.append(dict(cold=vm["cold"], hints_enabled=vm["source_hints"], slots=vm["memslots"],
                         bound=vm["bound"], hints=vm["hints"], binds=stats["binds"], private=sum(ops),
                         probe=ops[5], register=ops[0], release=ops[1], hint=ops[4], windows=ops[6] + ops[7],
                         budget_B=(stats["restore"] or [None])[0],
                         restored_B=(stats["restore"] or [None, None])[1],
                         **{k: stats[k] for k in ("errors", "standard", "bytes", "partial",
                                                   "interrupted", "stalled", "failed")}))
    # The rejected VMM cannot serve query. Only its external attempts are observable.
    if stale and mode == "on":
        check(len(external) == 1 and next(iter(external.values())) == {"4028aee1": 5, "c040aed5": 0},
              "stale binding attempt")
    else:
        check(not external, "unaccounted ioctl attempt")
    return rows


def audit_preparation(cell, boot, build):
    cleanup = load(cell / "preparation-cleanup.json")
    check(not any(cleanup[k] for k in ("errors", "processes", "mounts", "ublk", "forced_stop"))
          and cleanup["credentials_removed"], "preparation cleanup")
    flush, = load(cell / "flush-audits.json")
    check(flush["boot_id"] == boot and flush["build_id"] == build and flush["durable_flush"]
          and flush["flush_delta"] > 0 and set(flush["synced"]) == {"upper.data", "upper.index"},
          "invalid FLUSH audit")
    return flush["flush_delta"]


def writer_pages(folder, result, stage):
    graph = load(folder / "graph.json")
    check(graph["digest"] == graph_id(graph) == result["graph_id"] and graph["phase"] == stage, "file graph")
    verify_events(graph, result)
    check_path(result["events"], graph)
    validate_dax(result["events"], result["backend"], fair=True)
    validate_audit(result, load(folder / "ram-verified.json"))
    check_policy(result, "C")
    info = load(folder / "actions.json")["info"]
    cuts, versions = {None: 0}, {None: "base"}
    for wave in graph["waves"]:
        for path in wave["paths"]:
            name, parent = path["id"], path["parent"]
            cuts[name] = archive(folder, path, result["events"], cuts[parent])[0]["cut"]
            versions[name] = {"writer": "page", "left": "left"}.get(name, versions[parent])
            check(info[name]["before"]["ram"] == versions[parent]
                  and info[name]["after"]["ram"] == versions[name], "wrong RAM version")
    cap, = [e["dax"]["capture"] for e in result["events"]
            if e["kind"] == "SNAPSHOT" and e["branch_id"] == "writer"]
    pp = pages(info["writer"]["sources"]["tiny"], cap["bindings"])
    check(len(pp) == len({p[1] for p in pp}) == 1024 and all(p[2] for p in pp), "fixture pages")
    return graph, info, pp


def gate(folder, result):
    graph, info, pp = writer_pages(folder, result, "gate")
    for branch, versions in dict(left=["page", "left"], right=["page", "page"], grand=["left"],
                                 original=["base"], published=["page"]).items():
        reads = [op for op in info[branch]["ops"] if op["action"] == "read"]
        for op, ver in zip(reads, versions, strict=True):
            check(op["mode"] == 0o640 and op["size"] == 4 << 20 and
                  op["hashes"] == graph["hashes"]["tiny/" + ver]["hashes"], "wrong fixture")
    shared = folder / "writer.shared"
    check(sha256(shared.read_bytes()).hexdigest() == info["writer"]["shared"], "gate PFNs")
    pairs = {tuple(x[:3]): x[3:] for x in load(shared)}
    sides = [list(events(folder, name)(info[name]["ops"][0])) for name in ("left", "right")]
    out = classify(None, pp, range(len(pp)), *map(demand, sides), pairs)
    out["file_read_B"] = sum(requests(rows, {p[0] for p in pp})[0]["file_read_B"] for rows in sides)
    check(not out["different"] and out["shared"] == out["both"] > 0, "divergent controlled pages")
    return dict(hashes_checked=7, **out)


def paired_frames(pp, entries):
    pair = {tuple(x[:3]): x[3:] for x in entries}
    matches = {}
    distinct = 0
    for i, (_, key, _) in enumerate(pp):
        a, b = pair.get(key, (None, None))
        if a and b:
            if a == b:
                matches[i] = a
            else:
                distinct += 1
    return matches, distinct


def ordinary_pages(folder, layouts, live):
    """Classify first successful reads using the guest cache log up to that read.

    The freeze marker precedes handoff. Apply the restored suffix (including
    handoff evictions) before attributing an ordinary folio to a RAM hit.
    """
    prefix = State()
    for name in ("g0r2", "g1r2"):
        meta = load(folder / (name + ".json"))
        raw = (folder / (name + ".events")).read_bytes()
        prefix.feed(raw[:(meta["cut"] - meta["start"]) * RECORD.size], None)
    by_child = {}
    for child in ("g2r0", "g2r1"):
        meta = load(folder / (child + ".json"))
        raw = (folder / (child + ".events")).read_bytes()
        inside = {n for op in meta["ops"] for n in range(op["start"], op["end"])}
        cache = dict.fromkeys(prefix.cache, "inherited")
        first = {}
        for seq, (off, size, ino, gen, extra, tag) in enumerate(RECORD.iter_unpack(raw), meta["start"]):
            kind = chr(tag)
            if kind in "+-U":
                for index in range(off, off + size):
                    key = ino, gen, index
                    if kind == "+":
                        cache[key] = "added"
                    else:
                        cache.pop(key, None)
            elif seq in inside and (kind == "F" or (kind == "R" and not extra)):
                indices = (off,) if kind == "F" else range(off // PAGE, (off + size - 1) // PAGE + 1)
                for index in indices:
                    key = ino, gen, index
                    first.setdefault(key, cache.get(key, "absent"))
        by_child[child] = meta, raw, first
    result = {}
    for name, versions in live.items():
        kept = {key: full for key, (block, full) in versions.items()
                if block in layouts[name].index and layouts[name].index[block] == layouts["g1r2"].index.get(block)}
        both = set.intersection(*(reread(RECORD.iter_unpack(raw), meta, kept)
                                  for meta, raw, _ in by_child.values()))
        for full in (True, False):
            matched = [k for k in both if kept[k] == full]
            counts = {}
            for child, (_, _, first) in by_child.items():
                for state in ("inherited", "added", "absent"):
                    counts[child + "_" + state] = sum(first[k] == state for k in matched)
            result[name, full] = counts
    return result


def refault(folder, result, tables, key):
    graph, _, pp = writer_pages(folder, result, "refault")
    rejection = load(folder / "rejection.json")
    check(rejection["exit_code"] and "os error 116" in rejection["stderr"]
          and not rejection["stdout"].strip(), "missing ESTALE")
    for order in ORDERS:
        row = load(folder / (order + ".read"))
        shared = {}
        evidence = dict(**key, order=order, start=len(row["before"]), after=len(row["after"]),
                        reclaim_B=row["reclaim_request"], reclaim_errno=row.get("reclaim_errno", 0))
        for phase in ("initial", "reclaimed", "reread"):
            same, distinct = paired_frames(pp, row[phase])
            shared[phase] = same
            evidence[phase + "_same"] = len(same)
            evidence[phase + "_different"] = distinct
            evidence[phase + "_unknown"] = len(pp) - len(same) - distinct
            if phase == "reclaimed":
                continue
            resident = row["before" if phase == "initial" else "after"]
            for side in "LR":
                name = order + side
                sample = row[name + phase]
                check(sample["hashes"] == graph["hashes"]["tiny/page"]["hashes"], "wrong read")
                raw = list(events(folder, name)(sample))
                hits = demand(raw, (1, 2))
                count = sum(p[2] in hits for p in pp)
                stats = requests(raw, {p[0] for p in pp})[0]
                check(not stats["errors"], "guest request errors")
                tables["reads"].append(dict(**key, order=order, phase=phase, side=side,
                    resident_before=len(resident), resident_after=len(sample["resident"]),
                    first_ns=sample["first_ns"], elapsed_ns=sample["elapsed_ns"],
                    ns_per_mib=sample["elapsed_ns"] / 4, demand_B=count * 4096,
                    file_read_B=stats["file_read_B"], **sample["delta"]))
                resident = sample["resident"]
            evidence[phase + "_resident"] = len(resident)
        a, b = shared["initial"], shared["reread"]
        evidence["changed"] = sum(a[i] != b[i] for i in a.keys() & b.keys())
        check(not row["after"] and not shared["reclaimed"] and len(a) == len(b) == len(pp)
              and evidence["initial_resident"] == evidence["reread_resident"] == len(pp)
              and not evidence["reclaimed_different"], "refault not established")
        tables["refault"].append(evidence)


def diagnostics(root, lock, tables):
    stock = root / "l1d"
    probe = load(stock / "probe.json")
    check(probe["probe_errno"] == 25 and probe["boot"] == (stock / "final-boot").read_text().strip()
          and (stock / "exit").read_text().strip() == "0" and not (stock / "remaining").stat().st_size,
          "stock kernel qualification")
    graphs = {}
    for host, mode, cell in (("H0", "on", root / "on"), ("H0", "off", root / "off"),
                             ("H2", "off", stock / "receipts")):
        boot = lock["boot"] if host == "H0" else probe["boot"]
        flush = audit_preparation(cell, boot, lock["build"])
        stages = [("prepare", cell, 1), ("lifecycle", cell / "lifecycle/django/C", 5),
                  ("file-io", cell / "files/gate", 7), ("ref1", cell / "files/ref1", 8)]
        if host == "H0":
            stages.append(("ref2", cell / "files/ref2", 8))
        for stage, folder, count in stages:
            key = dict(host=host, mode=mode, stage=stage)
            trace = load(cell / (stage + "-trace.json"))
            vms = audit_ioctls(folder, mode, count, trace, stage.startswith("ref"))
            tables["vms"].extend(dict(**key, vm=i, **vm) for i, vm in enumerate(vms, 1))
            rec = dict(**key, vms=count, private=sum(x["4028aee1"] for x in trace["counts"].values()),
                       standard=sum(x["c040aed5"] for x in trace["counts"].values()),
                       bytes=sum(v["bytes"] for v in vms), lost=trace["written"] - trace["entries"])
            if stage == "prepare":
                rec["flush_delta"] = flush
            else:
                path = folder / "result.json"
                result = load(path)
                m = metrics(result)
                check(m["build"] == lock["build"] and m["durable_flush"] and m["arm"] == "C", "build")
                rec.update(graph=m["graph"], result_sha256=sha256(path.read_bytes()).hexdigest())
                if stage == "lifecycle":
                    aux = defaultdict(list)
                    layouts, live = import_module("improvements.file-lifecycle.scripts.edges").process(
                        folder, "django", aux)
                    cache = ordinary_pages(folder, layouts, live)
                    rec["direct_pages_per_child"] = len(result["versions"]["g2r0_pages"])
                    for row in aux["sharing"]:
                        check(not row["distinct"] and row["same"] == row["dax_both"]
                              and (row["same"] > 0 if row["full_page"] else True), "sharing")
                        tables["sharing"].append(dict(**key, **row, **cache[row["origin"], row["full_page"]]))
                else:
                    graph = load(folder / "graph.json")
                    # H0 gate predates the addition of refault to run.py. Compare all workloads and hashes.
                    graph.pop("digest")
                    rec["runner_sha256"] = graph["inputs"].pop("run.py")
                    check(graphs.setdefault(graph["phase"], graph) == graph, "diagnostic conditions differ")
                    if stage == "file-io":
                        tables["gate"].append(dict(**key, **gate(folder, result)))
                    else:
                        refault(folder, result, tables, key)
                        rec["rejected_errno"] = 116
            tables["ioctls"].append(rec)


def attribution(root, lock, tables):
    """Separate targeted runs after the cost series. No mixing with uninstrumented cells."""
    baseline = None
    for cell in sorted((root / "attribution").glob("*")):
        mode = load(cell / "target.json")["host_source"]
        folder = cell / "files/faults"
        result = load(folder / "result.json")
        graph = load(folder / "graph.json")
        check(graph["ept"] and metrics(result)["build"] == lock["build"], "wrong mechanism probe")
        batch = graph["demand_batch"]
        check((mode, batch) in (("on", "Y"), ("off", "Y"), ("off", "N"))
              and result["switches"] == {"count_writes": "Y", "demand_batch": batch}, "probe policy")
        common = {k: v for k, v in graph.items() if k not in ("demand_batch", "digest")}
        if baseline is None:
            baseline = common
        check(common == baseline, "changed fixture, code or order")
        audit_preparation(cell, lock["boot"], lock["build"])
        key = dict(host="H0", mode=mode, stage=cell.name, batch=batch)
        for path, stage, count in ((cell, "prepare", 1), (folder, "faults", 8)):
            trace = load(cell / (stage + "-trace.json"))
            vms = audit_ioctls(path, mode, count, trace, path == folder)
            tables["vms"].extend(dict(**key, phase=stage, vm=i, **vm) for i, vm in enumerate(vms, 1))
            tables["ioctls"].append(dict(**key, phase=stage, vms=count,
                private=sum(x["4028aee1"] for x in trace["counts"].values()),
                standard=sum(x["c040aed5"] for x in trace["counts"].values()),
                bytes=sum(v["bytes"] for v in vms), lost=trace["written"] - trace["entries"],
                graph=graph["digest"] if path == folder else None,
                rejected_errno=116 if path == folder else None))
        extra = defaultdict(list)
        refault(folder, result, extra, key)
        check(all(r["missed"] == 0 and not r["file_read_B"] and r["ept_pages"] <= 1024
                  for r in extra["reads"]), "incomplete EPT measurement")
        tables["refault"].extend(extra["refault"])
        tables["ept"].extend(extra["reads"])


def restore_diagnosis(root, lock, tables):
    from evaluation.workloads.runner.metrics import forks
    from .paired import REPO

    graph = load(REPO / "evaluation/workloads/graphs/django-patr.json")
    for cell in sorted((root / "restore").glob("*")):
        mode = load(cell / "target.json")["host_source"]
        audit_preparation(cell, lock["boot"], lock["build"])
        folder = cell / "replay/django-patr/C"
        result = load(folder / "result.json")
        m = metrics(result)
        check(m["graph"] == graph["digest"] and m["build"] == lock["build"] and m["cap_gib"] == 4
              and m["wait"] == "recorded" and not m["reclaim"], "restore diagnostic changed")
        verify_events(graph, result)
        validate_dax(result["events"], result["backend"], fair=True)
        validate_audit(result, load(folder / "ram-verified.json"))
        timeline = folder / "fork-timeline.jsonl"
        check_policy(result, "C", extra={"IDAX_FORK_TIMELINE": str(timeline.resolve())})
        key = dict(host="H0", mode=mode, stage="restore-" + cell.name)
        for path, phase, count in ((cell, "prepare", 1), (folder, "replay", 13)):
            trace = load(cell / (phase + "-trace.json"))
            vms = audit_ioctls(path, mode, count, trace)
            tables["vms"].extend(dict(**key, phase=phase, vm=i, **vm) for i, vm in enumerate(vms, 1))
            tables["ioctls"].append(dict(**key, phase=phase, vms=count,
                private=sum(x["4028aee1"] for x in trace["counts"].values()),
                standard=sum(x["c040aed5"] for x in trace["counts"].values()),
                bytes=sum(v["bytes"] for v in vms), lost=trace["written"] - trace["entries"],
                graph=graph["digest"] if path == folder else None))
        rows = list(map(json.loads, timeline.read_bytes().splitlines()))
        windows = [r for r in rows if r["event"] == "child_restore_windows"]
        vms = {v["sandbox_id"]: v for v in result["evidence"]["vms"]}
        starts = {e["branch_id"]: e for e in result["events"] if e["kind"] == "FORK"}
        origin = result["rollout_start_monotonic_ns"]
        for record in forks(result):
            start = starts[record["branch"]]
            sources = vms[start["sandbox_id"]]["root_sources"]
            ready, = [w for w in windows if all(Path(w["work"]).name in Path(s["path"]).parts for s in sources)]
            windows.remove(ready)
            check(origin + start["start_ns"] <= ready["start_ns"] <= ready["end_ns"] <= origin + start["end_ns"]
                  and ready["budget_bytes"] == ready["prefault_bytes"] == 131072, "restore timeline")
            durations = {}
            for label in ("storage_broker", "fc_launch", "load_snapshot", "bind_sources", "restore_windows",
                          "resume_vsock_thaw", "envd_ready"):
                span, = [r for r in rows if r["work"] == ready["work"] and r["event"] == "child_" + label]
                durations[label + "_ms"] = (span["end_ns"] - span["start_ns"]) / 1e6
            tables["restore"].append(dict(**key, branch=record["branch"], parent=record["parent"],
                restore_ms=record["restore_ms"], first_ms=record["first_ms"], **durations,
                prefault_B=ready["prefault_bytes"], hint_count=ready["hint_count"],
                hint_ms=ready["hint_ns"] / 1e6, prefault_ms=ready["prefault_ns"] / 1e6))
        check(not windows, "extra restore window")
