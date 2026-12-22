"""Common file, checkpoint and recovery accounting for the matched zero-wait batches."""
from hashlib import sha256
import json
from statistics import median

from . import parity as p

check, load = p.check, p.load
STAGES = ("prepare_ns", "pause_ns", "save_ns", "ram_scan_ns", "ram_export_ns", "ram_dirty_bytes",
          "ram_discarded_bytes", "ram_zeroed_bytes", "ram_rehash_ns", "ram_sync_ns", "artifact_publish_ns")
GUEST = ("freeze_ns", "report_free_ns", "report_free_ioctl_ns", "pre_sync_ns", "freeze_ioctl_ns")


def measure(cell, arm, n, label, lock, tables, *, display=None):
    folder = cell / "files" / label
    check(not (cell/"runtime").exists() and not (cell/"prepared-caches").exists(), "unreleased test")
    t, result = p.audit(cell, arm, n, label, lock)
    check(result["image_cache_reused"], "unprepared image")
    vms = {v["sandbox_id"]:v for v in result["evidence"]["vms"]}
    check(len(vms) == 4 and all(v["free_page_reporting"] for v in vms.values()), "missing VMs")
    meta = dict(arm=display or arm, case=label, round=n)
    t["arm"] = meta["arm"]
    chain = load(folder / "actions.json")["info"]
    t.update(build=lock["build"], resident_pages=None if arm=="A" else len(chain["left"]["before"]),
             sources=None if arm=="A" else len(chain["writer"]["sources"]["tiny"]),
             elapsed_ns=result["elapsed_ns"], major=result["major_faults"], gib_s=result["memory_gib_seconds"],
             retire_ns=sum(e["elapsed_ns"] for e in result["events"] if e["kind"]=="RETIRE"),
             close_ns=result.get("service_close_ns"), pressure_us=result["pressure"]["some_us"])
    times = {f["sandbox_id"]:f for f in result["lifecycle"] if f["operation"]=="fork"}
    checks = []
    events = result["events"]
    for e in events:
        branch, kind = e["branch_id"], e["kind"]
        if kind == "START":
            t["start_ns"] = e["elapsed_ns"]
        elif kind == "SNAPSHOT":
            row = dict(meta, branch=branch, create_ns=e["create_ns"], elapsed_ns=e["elapsed_ns"],
                       layer_B=e["ram_layers"][-1]["size"])
            if arm != "A":
                stages = e["dax"]["capture"]["stages"]
                row.update({key:e["timing"][key] for key in STAGES})
                row.update({key:stages[key] for key in GUEST})
            tables["saves"].append(row)
            t["save_"+branch+"_ns"] = row["create_ns"]
        elif kind == "FORK":
            timing = times.pop(e["sandbox_id"])
            check(e["snapshot_id"] == timing["snapshot_id"] and "restore_io" not in e["ram_backing"]
                  and timing["restore_request_ns"] + timing["reconnect_ns"] <= timing["executable_ready_ns"]
                  <= e["elapsed_ns"], "inconsistent FORK timing")
            row = dict(meta, branch=branch, fork_ns=e["elapsed_ns"],
                       request_ns=timing["restore_request_ns"], reconnect_ns=timing["reconnect_ns"],
                       ready_ns=timing["executable_ready_ns"], rest_ns=e["elapsed_ns"]-timing["executable_ready_ns"])
            if arm != "A":
                device, = [d for d in p.report.jsonlines(folder/"host-source.jsonl")
                           if d["pid"] == vms[e["sandbox_id"]]["pid"] and d["stage"] == "exit"]
                for op in ("read","mmap"):
                    for k in ("requests","bytes","ns","file_calls","file_bytes","file_ns"):
                        row[op+"_"+k] = device["advice"][op].get(k)
            tables["forks"].append(row)
            t["fork_"+branch+"_ns"] = row["fork_ns"]
        if "exit_guest_capabilities" in e and arm in ("report", "combined"):
            counts = e["exit_guest_capabilities"]["checkpoint_counts"]
            check(len(counts) == 4 and not counts[-1], "report counter fallback")
            checks.append(counts)
            tables["counts"].append(dict(meta, branch=branch, skips=counts[0], visits=counts[1],
                                         marks=counts[2], fallbacks=counts[3]))
    check(not times and (arm not in ("report", "combined") or (checks and any(c[0] for c in checks))), "incomplete readback")
    tables["measurements"].append(t)


def summaries(tables):
    for arm in dict.fromkeys(t["arm"] for t in tables["measurements"]):
        values = [r for r in tables["measurements"] if r["arm"] == arm]
        costs = dict(arm=arm, samples=len(values))
        for key in ("elapsed_ns", "start_ns", "save_base_ns", "fork_writer_ns", "save_writer_ns",
                    "fork_left_ns", "fork_right_ns", "retire_ns", "cpu_us", "peak_B", "major",
                    "gib_s", "read_B", "write_B", "pressure_us"):
            costs[key] = median(row[key] for row in values)
        saves = [s for s in tables["saves"] if s["arm"] == arm and s["branch"] == "writer"]
        if "prepare_ns" in saves[0]:
            for key in (*STAGES, *GUEST):
                costs["writer_" + key] = median(r[key] for r in saves)
        for side in ("writer","left","right"):
            forks = [f for f in tables["forks"] if f["arm"] == arm and f["branch"] == side]
            check(len(forks) == len(values) == len(saves), "incomplete lifecycle")
            for key in ("request_ns","reconnect_ns","ready_ns","rest_ns"):
                costs[side+"_"+key] = median(row[key] for row in forks)
        tables["summary"].append(costs)


def inside_gap(folder, start, end):
    """Only use pairs of CPU samples strictly inside the gap. No extrapolation."""
    with (folder / "monitor/host-timeseries.jsonl").open() as src:
        samples = [c for line in src if start < (c := json.loads(line)["cpu"])["monotonic_ns"] < end]
    if len(samples) < 2:
        return len(samples), None, None
    first, last = samples[0], samples[-1]
    return (len(samples), last["monotonic_ns"] - first["monotonic_ns"],
            last["cgroup"]["usage_usec"] - first["cgroup"]["usage_usec"])


def partition(folder, row):
    """Partition one stopped file graph, irrespective of the batch layout."""
    arm, case = row["arm"], row["case"]
    raw = (folder / "result.json").read_bytes()
    check(sha256(raw).hexdigest() == row["result"], "receipt digest mismatch")
    result = json.loads(raw)
    check(result["status"] == "PASS" and result["graph_id"] == row["graph"]
          and result["build_id"] == row["build"] and result["wait"] == "zero"
          and result["elapsed_ns"] == int(row["elapsed_ns"]), "wrong run")
    events = {(e["kind"], e["branch_id"]): e for e in result["events"]}
    check(len(events) == len(result["events"]), "duplicated event")
    boot = events["START", "base"]
    s0, s1 = events["SNAPSHOT", "base"], events["SNAPSHOT", "writer"]
    r0, r1 = events["RETIRE", "base"], events["RETIRE", "writer"]
    fw = events["FORK", "writer"]
    pair = [events["FORK", k] for k in ("left", "right")]
    exits = [events["RETIRE", k] for k in ("left", "right")]
    first = min(e["start_ns"] for e in pair)
    ready = max(e["end_ns"] for e in pair)
    exit_start = min(e["start_ns"] for e in exits)
    exit_end = max(e["end_ns"] for e in exits)
    for group in (pair, exits):
        check(max(e["start_ns"] for e in group) <= min(e["end_ns"] for e in group),
              "expected overlapping siblings")
    start, = (e for e in result["lifecycle"] if e["operation"] == "start")
    reads = int(row["left_total_ns"]) + int(row["right_total_ns"])
    write = int(row["write_total_ns"])
    # Execution between the sibling barriers includes serial reads and both
    # commands. The guest windows are contained in it and counted exactly once.
    wall = dict(
        cold_request=start["start_request_ns"],
        cold_prepare=start["start_prepare_ns"],
        cold_other=boot["elapsed_ns"] - start["start_request_ns"] - start["start_prepare_ns"],
        fixture=s0["start_ns"] - boot["end_ns"],
        base_create=s0["create_ns"],
        base_post=s0["elapsed_ns"] - s0["create_ns"],
        base_gap=r0["start_ns"] - s0["end_ns"],
        writer_fork=fw["elapsed_ns"],
        write_window=write,
        writer_other=s1["start_ns"] - fw["end_ns"] - write,
        writer_create=s1["create_ns"],
        writer_post=s1["elapsed_ns"] - s1["create_ns"],
        writer_gap=r1["start_ns"] - s1["end_ns"],
        sibling_fork=ready - first,
        read_windows=reads,
        readers_other=exit_start - ready - reads,
        retire=r0["elapsed_ns"] + r1["elapsed_ns"] + exit_end - exit_start,
        barriers_release=(boot["start_ns"] + (fw["start_ns"] - r0["end_ns"])
                          + (first - r1["end_ns"]) + (result["elapsed_ns"] - exit_end)),
    )
    check(min(wall.values()) >= 0 and sum(wall.values()) == result["elapsed_ns"], "time accounting")
    origin = result["rollout_start_monotonic_ns"]
    count, span, cpu = inside_gap(folder, origin + s0["end_ns"], origin + r0["start_ns"])
    return dict(arm=arm, case=case, **{k + "_ns": v for k, v in wall.items()},
                elapsed_ns=result["elapsed_ns"], gap_samples=count, gap_sample_span_ns=span,
                gap_sample_cpu_us=cpu)


def summarize(cell, arm, key, label, lock, tables, sequence):
    measure(cell, arm, 1, label, lock, tables, display=key)
    t = tables["measurements"][-1]
    r = load(cell/"files"/label/"result.json")
    es = r["events"]
    saves = [e for e in es if e["kind"] == "SNAPSHOT"]
    pair = [e for e in es if e["kind"] == "FORK" and e["branch_id"] in ("left", "right")]
    life = r["lifecycle"][0]
    check(life["operation"] == "start" and es[2]["kind"] == "RETIRE" and len(pair) == len(saves) == 2,
          "changed timing boundaries")
    t.update(series=sequence, start_request_ns=life["start_request_ns"], start_prepare_ns=life["start_prepare_ns"],
             gap_ns=es[2]["start_ns"] - saves[0]["end_ns"],
             siblings_ns=max(e["end_ns"] for e in pair)-min(e["start_ns"] for e in pair))
    tables["intervals"].append(partition(cell/"files"/label, t))
    # Only count samples inside the request. The first is not a launch timestamp.
    parent = r["evidence"]["vms"][0]["pid"]
    start = r["rollout_start_monotonic_ns"] + es[0]["start_ns"]
    trace = p.report.jsonlines(cell/"files"/label/"monitor/host-timeseries.jsonl")
    ticks = [(cpu["monotonic_ns"] - start, item["ticks"])
             for sample in trace if start < (cpu := sample["cpu"])["monotonic_ns"] < start + t["start_request_ns"]
             for proc, item in cpu["processes"].items()
             if proc.split(":")[0] == str(parent) and item["category"] == "vmm"]
    check(len(ticks) >= 2, "no cold VMM samples")
    tables["boot"].append(dict(arm=key, case=label, request_ns=t["start_request_ns"],
            first_sample_ns=ticks[0][0], remaining_ns=t["start_request_ns"]-ticks[0][0],
            samples=len(ticks), quiet_pairs=sum(b[1] == a[1] and a[1] > 0 for a, b in zip(ticks, ticks[1:])),
            tick_delta=ticks[-1][1]-ticks[0][1]))
    if arm != "A":
        for row, event in zip(tables["saves"][-2:], saves, strict=True):
            timing = event["timing"]
            row.update({k: v for k, v in timing.items()
                        if k.startswith(("ram_stream_", "ram_reused_", "ram_rehash_", "ram_store_"))})
            if key.endswith("-tuned"):
                check(timing["ram_reused_bytes"] == row["layer_B"] and not timing["ram_rehash_bytes"],
                      "RAM readback fell back")
        check(not any(e["exit_guest_capabilities"]["checkpoint_counts"][-1]
                      for e in es if "exit_guest_capabilities" in e), "guest report fallback")
    return t


def costs(root, seq, arms, labels, out, screens):
    entry = load(root/(seq+".json"))
    check(entry["arms"] == arms and entry["labels"] == labels, "sample selection drift")
    graph = {}
    check(len({v["boot"] for v in entry["locks"].values()}) == 1, "different boot")
    check(len({v["fixture"] for v in entry["locks"].values()}) == 1, "different fixture")
    check(len({p.run.canonical(v["scripts"]) for k,v in entry["locks"].items() if k != "A"}) == 1,
          "different runners")
    for index, choice in enumerate(arms):
        cell = root/f"{seq}-{index}"
        lock = entry["locks"][choice]
        check(lock == load(cell/"lock.json"), "cost lock")
        if choice == "A":
            check(lock["build"] == p.UPSTREAM, "unexpected AgentENV")
        else:
            check(lock["ram_lower"] == "buffered" and lock["install"] == "standard-kvm-" + choice.removesuffix("-buffered"),
                  "different candidate")
            if choice in screens:
                previous = screens[choice]
                check(all(v == lock[k] for k, v in previous.items() if k != "scripts"), "gate drift")
                before, after = previous["scripts"], lock["scripts"]
                # The tuned gate preceded the addition of the cost scheduler itself.
                check(before.items() <= after.items() and after.keys() - before.keys() <=
                      {"improvements/standard-kvm/scripts/tune_cost.py"}, "different runner from gate")
            else:
                check(choice == "combined-buffered" and lock["build"].startswith("6b9fe8a15bf6"), "missing gate")
        for label in labels:
            t = summarize(cell, "A" if choice=="A" else "C", seq+"-"+choice.removesuffix("-buffered"),
                          label, lock, out, seq)
            check(graph.setdefault(label, t["graph"]) == t["graph"], "unmatched file graph")


def overview(out):
    summaries(out)
    for summary in out["summary"]:
        values = [r for r in out["measurements"] if r["arm"] == summary["arm"]]
        for key in ("gap_ns", "start_request_ns", "start_prepare_ns", "siblings_ns"):
            summary[key] = median(r[key] for r in values)
        summary["sum_elapsed_ns"] = sum(r["elapsed_ns"] for r in values)


def scripts(lock):
    return sha256(json.dumps(lock["scripts"], sort_keys=True).encode()).hexdigest()


def compare(out):
    for arm in {r["arm"]: None for r in out["measurements"]}:
        if arm.endswith("-A"):
            continue
        base = arm.split("-")[0] + "-A"
        for rows, label, fields in [
            ("measurements", case, ("write_total_ns",) if case in ("write", "random")
              else ("left_elapsed_ns", "right_elapsed_ns", "left_total_ns", "right_total_ns")) for case in p.CASES
        ] + [("summary", "lifecycle", ("save_base_ns", "fork_writer_ns", "save_writer_ns",
                                        "fork_left_ns", "fork_right_ns", "siblings_ns"))]:
            samples = {t["arm"]: t for t in out[rows] if t.get("case", "lifecycle") == label}
            for field in fields:
                a, b = samples[base][field], samples[arm][field]
                out["comparison"].append(dict(arm=arm, case=label, metric=field, upstream=a,
                    candidate=b, ratio=b/a, within_105=b*100 <= a*105))
