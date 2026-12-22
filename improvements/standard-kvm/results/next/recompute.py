"""Offline verification of the standard KVM follow-up. No changes to the old series."""
from collections import Counter, defaultdict
from importlib import import_module
from pathlib import Path
from statistics import median
import sys

phase = "improvements.standard-kvm.scripts."
recheck = import_module(phase + "recheck")
after, report, evidence = recheck.after, recheck.report, recheck.evidence
check, load, location = recheck.check, recheck.load, recheck.location
sha = after.sha


def identity(lock, ref, mode):
    check(lock["candidate"] == mode, "unexpected mode")
    check({k:v for k,v in lock.items() if k not in ("scripts", "candidate")} ==
          {k:v for k,v in ref.items() if k not in ("scripts", "candidate")}, "different binary or settings")
    changed = {p for p in lock["scripts"].keys() | ref["scripts"].keys()
               if lock["scripts"].get(p) != ref["scripts"].get(p)}
    check(changed <= {"improvements/standard-kvm/scripts/recheck.py"}, "different implementation")


def screen(root, n, name, table):
    cell = root / name
    lock = load(cell / "lock.json")
    identity(lock, n, n["candidate"] if name == "selected" else name)
    path = cell / "files/ept1"
    held = name != "stream"
    if name in ("selected", "restore"):
        local = recheck.screened(root, lock, name)
    else:
        local = defaultdict(list)
        report.diagnostic_cell(cell, "off", lock, local, gate=held, held=held)
        after.readback(cell, path, lock)
        if held:
            after.readback(cell, cell / "files/gate", lock)
            check(load(path / "held.read")["bounds"]["complete"], "no alias and EOF check")
    check(dict(local) == load(cell / "verified.json") and not (cell / "runtime").exists()
          and not (cell / "prepared-caches").exists(), "unfinished or changed screen")
    table["ioctls"].extend(local["ioctls"])
    table["gate"].extend(dict(cell=name, **r) for r in local["gate"])
    runs = len(load(path / "actions.json")["info"]["writer"]["sources"]["tiny"])
    for row in local["diagnostics"]:
        order = row["order"]
        h = load(path / (order + ".read"))
        data = h[order + row["side"] + row["phase"]]
        if order == "shuffle":
            check(not row["advice_target"] and not row["completed_pages"], "random speculation")
        if order != "held":
            if name in ("stream", "restore") or order == "mmap":
                check(not row["already_present"] and not row["single_resolve"], "unexpected guest path")
            if name != "stream" or order != "pread":
                check(not row["short_skipped"], "unexpected short skip")
        table["diagnostics"].append(dict(cell=name, runs=runs, attempts=len(h["attempts"]),
            first_remaining=len(h["attempts"][0]["after"]), remaining=len(h["after"]),
            first_ns=data["first_ns"], elapsed_ns=data["elapsed_ns"], **row))


def windows(folder, local, rows, name):
    result = load(folder / "result.json")
    forks = {e["branch_id"]: e for e in result["events"] if e["kind"] == "FORK"}
    cuts = {e["snapshot_id"]: e for e in result["events"] if e["kind"] == "SNAPSHOT"}
    vms = {v["sandbox_id"]: v for v in result["evidence"]["vms"]}
    timeline = [w for w in report.jsonlines(folder / "fork-timeline.jsonl")
                if w["event"] == "child_restore_windows"]
    ready = {r["pid"]: r for r in report.jsonlines(folder / "host-source.jsonl") if r["stage"] == "ready"}
    exits = {r["pid"]: r for r in report.jsonlines(folder / "host-source.jsonl") if r["stage"] == "exit"}
    devices = {}
    counts = Counter(f["ram_backing"]["diskseq"] for f in forks.values())
    for row in local["restore"] or local["forks"]:
        f = forks[row["branch"]]
        vm = vms[f["sandbox_id"]]
        w, = [w for w in timeline if all(Path(w["work"]).name in Path(s["path"]).parts
                                       for s in vm["root_sources"])]
        timeline.remove(w)
        dev = ready[vm["pid"]]
        check(w["restore_order"] == "longest" and w["fast_order"]
              and w["fast_order_used"] == dev["fast_order_used"]
              and row["hint_count"] == w["hint_count"] and row["prefault_ns"] == w["prefault_ns"]
              and sum(h["length"] for h in w["prefault_runs"]) == 131072, "restore window")
        if w["fast_order_used"]:
            check(len(w["prefault_runs"]) == 1 and row["standard"] == 1, "unexpected fast plan")
        cut = cuts[f["snapshot_id"]]
        parent = exits[vms[cut["sandbox_id"]]["pid"]]
        bindings = {(b["binding"], b["generation"]): b for b in cut["dax"]["capture"]["bindings"]
                    if b["kind"] == 0}
        base = 0
        for span in w["prefault_runs"]:
            b = bindings[span["index"], span["generation"]]
            check(b["offset"] <= span["offset"] and span["offset"] + span["length"] <= b["offset"] + b["length"]
                  and span["length"] > 0 and not (span["offset"] | span["length"]) % 4096,
                  "different generation or out of bounds")
            if not b["slot"]:
                base += span["length"]
        # Only the cold parent carries all input hints in the stopped evidence.
        hints = parent.get("saved_hints")
        if hints is not None and w["fast_order_used"]:
            best = max(hints, key=lambda h: h["length"])
            check(len(hints) == w["hint_count"] and best["length"] >= 131072
                  and [dict(best, length=131072)] == w["prefault_runs"], "wrong longest span")
        row.update(order=w["restore_order"], base_B=base, incremental_B=131072-base,
                   parent_hints_saved=hints is not None)
        if hints:
            row["longest_B"] = max(h["length"] for h in hints)
        ram = f["ram_backing"]
        seq = ram["diskseq"]
        device = devices.setdefault(seq, len(devices)+1)
        io = ram["restore_io"]
        check(all(type(v) is int and v >= 0 for v in io.values()), "bad device sample")
        rows.append(dict(cell=name, device=device, siblings_including_self=counts[seq],
                         fast_order_used=w["fast_order_used"], **io, **row))
    check(not timeline, "orphan window")


def micro(root, lock, table, job, previous, arm):
    cell = root / job[0]
    folder = location(cell, job[2])
    local = defaultdict(list)
    end = report.unit(root, lock, local, job, previous)
    if arm != "K":
        after.readback(cell, folder, lock)
    info = load(folder / "actions.json")["info"]
    result = load(folder / "result.json")
    row, = local["baseline"]
    before = info["writer"]["state"]["mm"]
    after_mm = info["right"]["state"]["mm"]
    check(after_mm[4] >= before[4] and after_mm[5] >= before[5], "registration reset")
    check(all("restore_io" not in f.get("ram_backing", {}) for f in result["events"]),
          "diagnostic device sampling in timing")
    row.update(group=arm, source_runs=len(info["writer"]["sources"]["tiny"]),
               extra_regions=after_mm[4]-before[4], extra_registration_ns=after_mm[5]-before[5])
    # Exit counters are for the entire right VM. The diagnostic windows
    # are the only ones with file coordinates and per-call attribution.
    if arm != "K":
        fork, = [f for f in result["events"] if f["kind"] == "FORK" and f["branch_id"] == "right"]
        vm, = [v for v in result["evidence"]["vms"] if v["sandbox_id"] == fork["sandbox_id"]]
        dev, = [r for r in report.jsonlines(folder / "host-source.jsonl")
                if r["pid"] == vm["pid"] and r["stage"] == "exit"]
        for op in ("read", "mmap"):
            for metric in ("requests", "bytes", "ns"):
                row["vm_" + op + "_" + metric] = dev["advice"][op][metric]
    table["timings"].append(row)
    cost, = local["costs"]
    cost.update(group=arm, cpu_us=result["host_total_cpu"]["usage_usec"], peak_B=result["memory_peak_bytes"],
                read_B=result["io_delta"].get("rbytes", 0), write_B=result["io_delta"].get("wbytes", 0))
    table["costs"].append(cost)
    return end


def comparisons(rows):
    for task in recheck.ORDERS:
        for field, limit in (("elapsed_ns", 100), ("total_ns", 105)):
            points = {}
            for arm in "KON":
                raw = [r for r in rows if r["task"] == task and r["group"] == arm]
                check([r["round"] for r in raw] == [1, 2, 3], "missing round")
                points[arm] = [r[field] for r in raw]
            k, o, n = [median(points[g]) for g in "KON"]
            item = dict(task=task, metric=field, K=k, O=o, N=n, N_K=n/k, N_O=n/o,
                        limit_pct=limit, K_ok=n*100 <= limit*k, O_ok=n*100 <= limit*o)
            for arm, v in points.items():
                item[arm+"_min"], item[arm+"_max"] = min(v), max(v)
            for i in range(3):
                item["N_O_"+str(i+1)] = points["N"][i]/points["O"][i]
            yield item


def replay(root, lock, job, table, full=False):
    cell = root / job[0]
    folder = location(cell, job[2])
    local = defaultdict(list)
    report.unit(root, lock, local, job, 0, fork_trace=full)
    after.readback(cell, folder, lock)
    # The common runner calls every stock-host experiment "O". Only the
    # restore-only mode is allowed through this follow-up's graph checks.
    check(lock["candidate"] == "restore", "unexpected graph mode")
    for entries in local.values():
        for entry in entries:
            if "group" in entry:
                entry["group"] = "R"
    table["ioctls"].extend(local["ioctls"])
    if job[2] == "readers":
        table["readers"].extend(local["readers"])
    else:
        if not full:
            evidence.selection(folder, local["restore"])
        windows(folder, local, table["restore"], job[0])
    if full:
        table["diagnostic_ruff"].extend(local["baseline"])
    table["graph_costs"].extend(dict(cell=cell.name, **r) for r in local["costs"])


def export(root, baseline, out):
    record = load(root / "checks.json")
    k = load(baseline / "lock-zero.json")
    check(sha(baseline / "lock-zero.json") == "7615eb474903dc07884159c82c7b11b8a151a58a35a3c0b675beec6a77a9f761",
          "wrong K inputs")
    o, n = record["O"], record["N"]
    original = load(root / "lock/original.json")
    check(sha(root / "lock/fixture") == n["fixture"] == k["fixture"]
          and sha(root / "lock/file_rq.ko") == n["module"]
          and original["build"] == "297a97f24cc0b8348eac0597d0acdbbd6b8bcb237d1fd15f4648fcb4472bc8fe",
          "fixture, module or original build drift")
    check({p:v for p,v in original.items() if p != "scripts"} == {p:v for p,v in o.items() if p != "scripts"}
          and o["candidate"] == "both" and n["candidate"] == "fastlookup"
          and n["build"] == "9427b48fae9d542d840759d50d42b0c7f4b971eef976d16aecdd84e93f817f61"
          and n["parent"] == o["parent"] == k["build"] and n["boot"] == o["boot"] != k["boot"]
          and {p for p in n if n[p] != o[p]} == {"candidate", "install", "build", "artifacts"}
          and {p for p in n["artifacts"] if n["artifacts"][p] != o["artifacts"][p]} == {"kernel", "firecracker"},
          "build or lock mismatch")
    table = defaultdict(list)
    for name in ("lookup", "stream", "selected", "restore"):
        screen(root, n, name, table)
    previous = 0
    for job in k["schedule"]:
        if job[1] == "K" and job[2] in recheck.ORDERS:
            previous = micro(baseline, k, table, job, previous, "K")
    check(record["jobs"] == [[arm, job] for arm, job in recheck.jobs()], "sequence")
    previous = 0
    for arm, job in record["jobs"]:
        previous = micro(root, record[arm], table, job, previous, arm)
    table["comparison"].extend(comparisons(table["timings"]))
    restore = load(root / "restore/lock.json")
    for name, label in (("restore-ruff", "ruff-first"), ("restore-first", "first"),
                        ("restore-readers", "readers")):
        note = load(root / (name + ".json"))
        identity(note["lock"], restore, "restore")
        check(note["job"] == [name, "O", label, 1], "wrong prefix")
        replay(root, note["lock"], note["job"], table)
    replay(root, restore, ["waves", "O", "ruff-bpo", 1], table, full=True)
    evidence.nested(root, restore, table)
    check(all(not r["external_private"] and not r["lost"] for r in table["ioctls"]), "ioctl loss")
    out.mkdir()
    for key, rows in table.items():
        report.dump(out / (key + ".csv"), rows)
    print({key: len(rows) for key, rows in table.items()})


if __name__ == "__main__":
    export(*map(Path, sys.argv[1:]))
