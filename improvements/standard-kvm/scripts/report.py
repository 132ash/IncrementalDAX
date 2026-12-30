"""Recompute the pre-reboot baseline from stopped private cells without a VM."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import median

from evaluation.checkpoint.files.account import demand, events, requests
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump, forks, percentile, quality, verify_events
from evaluation.workloads.tasks.xarray.legacy import PROBES, matched
from .reference import reference
from .verify import (BUDGET, ORDERS, PREFIX, application, common, desc, diag, load, location, paired,
                     qualify, schedule, sha, timing)


def check_a(root):
    graph, reviewed = reference(root / "oracle")
    check(graph == desc("xarray-bpo") and reviewed == load(root / "ref3/review.json"), "oracle mismatch")
    folder = root / "A3/replay/xarray-bpo/A"
    result = load(folder / "result.json")
    check(result["status"] == "PASS" and result["service_cleanup"]["verified"]
          and result["build_id"] == load(root / "lock/fair/upstream/build-manifest.json")["build_id"]
          and result["memory_limits"] == {"memory.max": str(int(30.5 * 2**30)), "memory.swap.max": "0"}
          and result["pre_run_backing_resident_bytes"] == 0 and not result["memory_events"]["oom"],
          "A verification")
    waves, digest = application(folder, result, graph)
    check([w["paths"] for w in waves] == [1, 4, 4], "first wave")
    return result, digest


def policies(rows):
    counts = {k: sum(x[k] for x in rows) for k in
              ("private", "probe", "register", "release", "hint", "standard", "bytes", "partial", "failed")}
    return dict(vms=len(rows), restores=sum(not x["cold"] for x in rows),
                restored_B=sum(x["restored_B"] or 0 for x in rows), **counts)


def io_diag(tables, cell, folder, name, mode, lock, stage, count):
    trace = load(cell / (name + "-trace.json"))
    if stage == "prepare":
        diag.audit_preparation(cell, lock["boot"], lock["build"])
        records = diag.audit_ioctls(folder, mode, 1, trace)
    else:
        r = load(folder / "result.json")
        _, records = common(folder, r, lock, mode, trace=trace, stale=stage == "ept")
        check(len(records) == count, "diagnostic reader count")
    tables["ioctls"].append(dict(batch=cell.name, stage=stage, mode=mode, **policies(records),
        external_private=sum(x["4028aee1"] for x in trace["counts"].values()),
        external_standard=sum(x["c040aed5"] for x in trace["counts"].values()),
        lost=trace["written"] - trace["entries"]))


def diagnostic(root, lock, tables):
    for name, mode in (("diag", "on"), ("diag0", "off")):
        diagnostic_cell(root / name, mode, lock, tables, gate=mode == "on", held=mode == "on")


def advice_stats(row, pp):
    """Separate coverage of the controlled 4 MiB scan from unrelated VMM calls."""
    trace = row.get("advice_trace")
    if trace is None:
        return {}
    check(not trace["lost"], "lost advice")
    keys = {p[2] for p in pp}
    seen, sent = set(), set()
    totals = Counter()
    for item in trace["events"]:
        prefix = (item["index"], item["generation"])
        start, n = item["offset"], item["length"]
        first = start + item["skip"]
        done = item["bytes"]
        check(0 <= done <= item["submitted"] and start <= first <= first + done <= start + n
              and not (first | done | n | start) % 4096 and not item["failed"], "invalid advice")
        proposed = {(*prefix, off) for off in range(start, start+n, 4096)}
        pages = {(*prefix, off) for off in range(first, first+done, 4096)}
        totals["advice_all"] += 1
        totals["advice_all_ns"] += item["ns"]
        if not proposed & keys:
            continue
        totals["advice_target"] += 1
        totals["target_ns"] += item["ns"]
        totals["submitted_B"] += item["submitted"]
        totals["ioctls"] += item["ioctls"]
        totals["dedup_B"] += item["skip"]
        totals["predicted_B"] += n
        totals["done_B"] += done
        totals["repeat_pages"] += len(pages & sent)
        seen.update(proposed)
        sent.update(pages)
    check(totals["ioctls"] <= row["delta"]["standard"], "advice counter discrepancy")
    return dict(predicted_pages=len(seen & keys), completed_pages=len(sent & keys),
                outside_pages=len(sent - keys), **{k: totals[k] for k in (
                    "advice_all","advice_all_ns","advice_target","target_ns","submitted_B",
                    "ioctls","dedup_B","predicted_B","done_B","repeat_pages")})


def file_window(row, pages, mode):
    """Measure overlap with the actual full scan. Do not infer completion of file advice."""
    observed, total, calls, elapsed = set(), 0, 0, 0
    for event in row["advice_trace"]["events"]:
        length = event.get("file_bytes", 0)
        if not length:
            continue
        check(mode in ("file", "near") and event["op"] == 6 and not event["skip"]
              and length == event["length"] and 8192 <= length <= 512*4096
              and length % 4096 == 0 and not event["failed"]
              and event["submitted"] == (min(65536, length) if mode == "near" else 0),
              "unexpected file advice")
        window = {(event["index"], event["generation"], event["offset"] + i)
                  for i in range(0, length, 4096)}
        if window & pages:
            observed.update(window)
            calls += 1
            total += length
            elapsed += event["file_ns"]
    return dict(file_calls=calls, file_requested_B=total, file_ns=elapsed,
                scan_pages=len(observed & pages), outside_scan=len(observed - pages),
                repeat_pages=total//4096-len(observed))


def diagnostic_cell(cell, mode, lock, tables, *, gate=True, held=True, ept="ept1"):
    io_diag(tables, cell, cell, "prepare", mode, lock, "prepare", 1)
    if gate:
        folder = cell / "files/gate"
        io_diag(tables, cell, folder, "gate", mode, lock, "gate", 7)
        result = diag.gate(folder, load(folder / "result.json"))
        check(result["shared"] == 1024 and result["file_read_B"] == 0, "gate sharing")
        tables["gate"].append(result)
    if not ept:
        return
    folder = cell / "files" / ept
    io_diag(tables, cell, folder, ept, mode, lock, "ept", 10 if held else 8)
    result = load(folder / "result.json")
    graph, _, pp = diag.writer_pages(folder, result, "refault")
    check(graph["inputs"]["fixture"] == lock["fixture"] and graph["ept"]
          and graph["demand_batch"] == "Y", "wrong EPT configuration")
    rejection = load(folder / "rejection.json")
    check(rejection["exit_code"] and "os error 116" in rejection["stderr"]
          and not rejection["stdout"].strip(), "missing stale generation rejection")
    for order in (*ORDERS, "held") if held else ORDERS:
        h = load(folder / (order + ".read"))
        shared = {}
        for phase in ("initial", "reclaimed", "reread"):
            same, diff = diag.paired_frames(pp, h[phase])
            check(not diff and len(same) == (0 if phase == "reclaimed" else 1024), "sharing or eviction")
            shared[phase] = same
        check(not h["after"], "remaining resident pages")
        for phase in ("initial", "reread"):
            resident = h["before" if phase == "initial" else "after"]
            for side in "LR":
                branch = order + side
                row = h[branch + phase]
                check(row["hashes"] == graph["hashes"]["tiny/page"]["hashes"]
                      and row["resident"] == list(range(1024)) and not row["delta"]["missed"],
                      "read, residency or EPT loss")
                raw = list(events(folder, branch)(row))
                hits = demand(raw, (1, 2))
                stats = requests(raw, {p[0] for p in pp})[0]
                check(not stats["errors"] and not stats["file_read_B"], "target block fallback")
                if order == "held":
                    check(row["same_vma"] and row["pid"] == h[branch + "initial"]["pid"]
                          and row["pte_after"] == 1024 and row["pte_before"] ==
                          (1024 if phase == "reread" else 0), "no continuously mapped guest PTEs")
                tables["diagnostics"].append(dict(mode=mode, order=order, phase=phase, side=side,
                    resident_before=len(resident), resident_after=len(row["resident"]),
                    shared=len(shared[phase]), changed=sum(a != shared["reread"][i]
                        for i, a in shared["initial"].items()) if phase == "reread" else None,
                    pte_before=row.get("pte_before"), pte_after=row.get("pte_after"),
                    useful_B=4194304, demand_B=4096 * sum(p[2] in hits for p in pp),
                    file_read_B=stats["file_read_B"], **row["delta"], **advice_stats(row, pp)))
                resident = row["resident"]

def fork_rows(folder, result, key, diagnostic):
    path = folder / "fork-timeline.jsonl"
    events = list(jsonlines(path)) if diagnostic else []
    launches = {e["branch_id"]: e for e in result["events"] if e["kind"] == "FORK"}
    handles = {v["sandbox_id"]: v for v in result["lifecycle"] if v["operation"] == "fork"}
    vms = {v["sandbox_id"]: v for v in result["evidence"]["vms"]}
    ready = {r["pid"]: r for r in jsonlines(folder / "host-source.jsonl") if r["stage"] == "ready"}
    windows = [r for r in events if r["event"] == "child_restore_windows"]
    origin = result["rollout_start_monotonic_ns"]
    for r in forks(result):
        branch = r["branch"]
        fork = launches.pop(branch)
        sid = fork["sandbox_id"]
        req = handles.pop(sid)
        vm = vms[sid]
        dev = ready[vm["pid"]]
        check(req["snapshot_id"] == fork["snapshot_id"] and req["executable_ready_ns"] <= fork["elapsed_ns"],
              "restored shell timing")
        row = dict(**key, branch=branch, parent=r["parent"], fork_ns=fork["elapsed_ns"],
                   first_ms=r["first_ms"], request_ns=req["restore_request_ns"],
                   reconnect_ns=req["reconnect_ns"], shell_ready_ns=req["executable_ready_ns"],
                   verify_ns=fork["elapsed_ns"] - req["executable_ready_ns"], bound=dev["bound"],
                   hints=dev["hints"], standard=dev["stats"]["standard"], prefault_B=dev["stats"]["restore"][1])
        if diagnostic:
            w, = [w for w in windows if all(Path(w["work"]).name in Path(s["path"]).parts
                                           for s in vm["root_sources"])]
            windows.remove(w)
            check(origin + fork["start_ns"] <= w["start_ns"] <= w["end_ns"] <= origin + fork["end_ns"]
                  and w["budget_bytes"] == w["prefault_bytes"] == BUDGET, "timeline attribution")
            for label in ("storage_broker", "fc_launch", "load_snapshot", "bind_sources", "restore_windows",
                          "resume_vsock_thaw", "envd_ready"):
                span, = [s for s in events if s["work"] == w["work"] and s["event"] == "child_" + label]
                row[label + "_ns"] = span["end_ns"] - span["start_ns"]
            row.update(hint_count=w["hint_count"], hint_ns=w["hint_ns"], prefault_ns=w["prefault_ns"])
        yield row
    check(not handles and not launches and not windows, "incomplete restore audit")


def jsonlines(path):
    return map(json.loads, path.read_bytes().splitlines())


def config_proof(root):
    new, old = load(root / "lock-zero.json"), load(root / "lock.json")
    probe = load(root / "host.json")
    check(new["schedule"] == list(schedule()) and new["wait"] == "zero" and new["boot"] == probe["boot"]
          and new["release"] == probe["kernel"] == "6.19.9-idax-asb-host" and probe["probe_errno"] == 0
          and probe["api"] == 12 and probe["ept"] == "Y" and probe["readonly"] and probe["prefault"]
          and probe["ublk"] and {"cpu", "io", "memory"} <= set(probe["controllers"])
          and new["cpus"] == list(range(8, 56, 2)) and new["numa"] == 0, "host lock")
    key = "improvements/standard-kvm/scripts/"
    check(old["scripts"][key + "run.py"] == sha(root / "meta/pre-zero/run.py")
          and all(old[k] == new[k] for k in old if k != "scripts")
          and {k for k, v in new["scripts"].items() if old["scripts"].get(k) != v} ==
          {key + "run.py", key + "verify.py"} and old["scripts"].keys() <= new["scripts"].keys(),
          "unexpected changes between timing schedules")
    for file, digest in new["scripts"].items():
        check(sha(paired.REPO / file) == digest, "locked file changed " + file)
    check(sha(root / "lock/fixture") == new["fixture"], "binary drift")
    for filename in ("ruff-bpo.json", "xarray-bpo.json"):
        rel = "evaluation/workloads/graphs/" + filename
        check(sha(root / "locked-inputs" / rel) == new["scripts"][rel], "graph backup")
    return new


def xarray_results(tables, key, result, digest):
    graph = matched(desc("xarray-bpo"), result["events"])
    verify_events(graph, result)
    outcomes = {op["action"]: op["status"] for w in graph["waves"] for p in w["paths"]
                for op in p["ops"] if op["kind"] == "TOOL"}
    statuses = Counter(outcomes.values())
    check(len(outcomes) == 104 and sum(e["kind"] == "ARTIFACT" for e in result["events"]) == 7,
          "terminal Xarray patches")
    tables["xarray"].append(dict(cell=key, **{"rc_" + str(k): statuses[k] for k in (0, 1, 127, 141)},
        **{k.replace("/", "_"): outcomes[k] for k in PROBES}, feedback_digest=digest))


def unit(root, lock, tables, job, previous, *, fork_trace=False):
    name, group, label, n = job
    cell = root / name
    folder = location(cell, label)
    result, m, vms, flush = qualify(cell, group, label, lock, fork_trace=fork_trace)
    env = load(cell / "end.json")
    start, end = result["rollout_start_monotonic_ns"], result["service_closed_at_ns"]
    check(lock["boot"] == env["boot"] and previous <= env["start_ns"] <= env["prepared_ns"] <= start
          < end <= env["finish_ns"] <= env["released_ns"] and not (cell / "runtime").exists()
          and not (cell / "prepared-caches").exists() and result["prepared_cache_verified"]
          and Path(result["prepared_cache_root"]).is_relative_to(cell / "prepared-caches")
          and Path(result["runtime"]).is_relative_to(cell / "runtime"), "clock or cache isolation " + name)
    key = dict(group=group, task=label, round=n)
    tables["costs"].append(dict(**key, prepare_ns=env["prepared_ns"] - env["start_ns"],
        close_ns=result["service_close_ns"], drain_ns=end - start - result["elapsed_ns"],
        released_ns=env["released_ns"] - start - result["elapsed_ns"], load1=env["loadavg"][0],
        load1_after=env["final_load"][0], some_us=m["some_us"], full_us=m["full_us"],
        cap_hits=m["cap_hits"], flush_delta=flush, **policies(vms), graph=result["graph_id"],
        result_sha256=sha(folder / "result.json")))
    requested = result["requested"]["env"]
    actual = result["evidence"]["services"]["server"]["env"]
    check(all(actual[k] == requested[k] for k in ("IDAX_COMPACT_MODE", "IDAX_COMPACT_SELECTIVE",
          "IDAX_RAM_ZEROED", "IDAX_CAPTURE_HANDOFF")), "service readback")
    check(requested["IDAX_COMPACT_MODE"] == "auto" and requested["IDAX_COMPACT_SELECTIVE"] == "on"
          and requested["IDAX_RAM_ZEROED"] == "on" and requested["IDAX_CAPTURE_HANDOFF"] == "on"
          and all(e["timing"]["ram_zeroed_bytes"] >= 0 for e in result["events"] if e["kind"] == "SNAPSHOT"),
          "capture policy")
    if label in ORDERS:
        data = timing(folder, result, label, lock)
        row = data["right"]["read"]
        tables["baseline"].append(dict(**key, **{k: v for k, v in row.items() if k != "hashes"},
            ns_per_mib=row["elapsed_ns"] / 4, left_pages=len(data["left"]["before"]),
            right_pages=len(data["right"]["before"]), left_ns=data["left"]["read"]["elapsed_ns"]))
    else:
        graph = desc(label)
        waves, digest = application(folder, result, graph)
        samples = list(fork_rows(folder, result, key, fork_trace or label in ("first", "ruff-first")))
        check(len(samples) == quality(graph)["forks"], "wrong fork count")
        if label in PREFIX:
            expected = (1, 2) if label == "ruff-first" else (4, 17)
            check((len(samples), m["calls"]) == expected and m["saves"] == 1, "wrong diagnostic subset")
            if label == "readers":
                from evaluation.checkpoint.files.readers import groups
                tables["readers"].extend(dict(group=group, **r) for r in groups(folder, result, lock["module"]))
            for stage, batch in (("prepare", vms[:1]), ("replay", vms[1:])):
                trace = load(cell / (stage + "-trace.json"))
                tables["ioctls"].append(dict(batch=name, stage=stage, mode="on" if group == "K" else "off", **policies(batch),
                    external_private=sum(x["4028aee1"] for x in trace["counts"].values()),
                    external_standard=sum(x["c040aed5"] for x in trace["counts"].values()),
                    lost=trace["written"] - trace["entries"]))
            if label != "readers":
                tables["restore"].extend(samples)
        else:
            tables["forks"].extend(samples)
            if label == "xarray-bpo":
                xarray_results(tables, name, result, digest)
            else:
                check((m["calls"], m["saves"], len(samples), m["ends"], m["passed"]) ==
                      (90, 4, 16, 13, 13), "Ruff verdict")
            span = next(w["fork_span_ms"] for w in waves if "fork_span_ms" in w)
            saves = [e for e in result["events"] if e["kind"] == "SNAPSHOT"]
            delays = [e for e in result["events"] if e["kind"] == "WAIT"]
            tables["baseline"].append(dict(**key, wall_ns=result["elapsed_ns"],
                fork_median_ns=median(v["fork_ns"] for v in samples), fork_count=len(samples),
                first_wave_ms=span, first_p95_ms=percentile([v["first_ms"] for v in samples
                    if v["first_ms"] is not None], 0.95),
                shell_median_ns=median(v["shell_ready_ns"] for v in samples),
                save_median_ns=median(e["create_ns"] for e in saves),
                saves=len(saves), calls=m["calls"], wait=result["wait"], wait_events=len(delays),
                wait_event_ns=sum(e["elapsed_ns"] for e in delays), cpu_us=result["host_total_cpu"]["usage_usec"],
                read_B=result["io_delta"].get("rbytes", 0), write_B=result["io_delta"].get("wbytes", 0),
                peak_B=result["memory_peak_bytes"], gib_s=m["gib_s"], installed=sum(
                    e["dax"]["capture"]["installed_pages"] for e in saves),
                zero_B=sum(e["timing"]["ram_zeroed_bytes"] for e in saves)))
    return env["released_ns"]


def export(root, out):
    lock = config_proof(root)
    tables = defaultdict(list)
    result, digest = check_a(root)
    xarray_results(tables, "A3", result, digest)
    diagnostic(root, lock, tables)
    previous = 0
    for job in schedule():
        previous = unit(root, lock, tables, job, previous)
    check(len(tables["baseline"]) == 18 and len(tables["forks"]) == 72
          and len(tables["restore"]) == 4, "missing cells")
    out.mkdir(exist_ok=False)
    for name, rows in tables.items():
        dump(out / (name + ".csv"), rows)
    print("verified", {k: len(v) for k, v in tables.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    export(args.root.resolve(), args.out.resolve())
