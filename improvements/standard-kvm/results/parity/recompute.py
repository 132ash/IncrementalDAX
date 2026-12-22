"""Offline, from stopped same-host receipts. Medians use the original nanoseconds."""
from collections import defaultdict
from importlib import import_module
from pathlib import Path
from statistics import median
import sys

from evaluation.workloads.runner.metrics import dump

scripts = "improvements.standard-kvm.scripts."
p = import_module(scripts + "parity")
trial = import_module(scripts + "trial")
check, load = p.check, p.load
STAGES = ("prepare_ns", "pause_ns", "save_ns", "ram_scan_ns", "ram_export_ns", "ram_dirty_bytes",
          "ram_discarded_bytes", "ram_zeroed_bytes", "ram_rehash_ns", "ram_sync_ns", "artifact_publish_ns")
GUEST = ("freeze_ns", "report_free_ns", "report_free_ioctl_ns", "pre_sync_ns", "freeze_ioctl_ns")


def summarize(cell, arm, n, label, lock, tables, *, display=None):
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


def screen(root, name, tables):
    t = p.validate_screen(root, name)
    folder = root / name / "files/ept1"
    _, _, pp = p.diag.writer_pages(folder, load(folder/"result.json"), "refault")
    pages = {x[2] for x in pp}
    for item in t["ioctls"]:
        check(not item["external_private"] and not item["lost"], "ioctl probe")
        tables["ioctls"].append(item)
    for row in t["diagnostics"]:
        order, side, phase = row["order"], row["side"], row["phase"]
        record = load(folder/(order+".read"))[order+side+phase]
        adv = set()
        calls = elapsed = 0
        for event in record["advice_trace"]["events"]:
            size = event.get("file_bytes", 0)
            if not size:
                continue
            check(name in ("ahead", "combined-buffered") and event["op"] in (5,6) and size == event["submitted"]
                  and not event["file_failed"] and not size % 4096 and 4*4096 <= size <= 512*4096,
                  "invalid ahead request")
            start = event["offset"] + event["skip"]
            keys = {(event["index"],event["generation"],offset) for offset in range(start,start+size,4096)}
            if keys & pages:
                calls += 1
                elapsed += event["file_ns"]
                adv |= keys
        check(not (adv - pages) and (order != "shuffle" or not adv), "file advice off target")
        tables["diagnostics"].append(dict(arm=name, file_calls=calls, file_ns=elapsed,
                                          file_pages=len(adv), **row))
    if name in ("ahead", "combined-buffered"):
        check(all(any(r["file_pages"] for r in tables["diagnostics"] if r["order"]==order and r["arm"]==name)
                  for order in ("pread", "mmap")), "missing file advice")


def comparison(tables):
    for case in p.CASES:
        sample = [r for r in tables["measurements"] if r["case"] == case and r["arm"] in ("A","C","O")]
        check(len({r["graph"] for r in sample}) == 1, "input mismatch")
        for key in ("left_elapsed_ns","right_elapsed_ns","left_total_ns","right_total_ns",
                    "write_total_ns","write_io_ns","write_fsync_ns","save_base_ns","save_writer_ns",
                    "fork_writer_ns","fork_left_ns","fork_right_ns","elapsed_ns","cpu_us","peak_B"):
            values = {}
            for arm in ("A","C","O"):
                data = [r[key] for r in sample if r["arm"] == arm]
                check(len(data) == (3 if case in p.cases(arm) else 0), "denominator")
                if data:
                    values[arm] = median(data)
            # Only the action, save and fork times gate parity. Retain components separately.
            metric = dict(case=case, metric=key, **values, C_over_A=values["C"]/values["A"],
                          within_5pct_A=100*values["C"] <= 105*values["A"])
            if "O" in values:
                metric.update(C_over_O=values["C"]/values["O"], within_5pct_O=100*values["C"] <= 105*values["O"])
            tables["medians"].append(metric)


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


def export(root, out):
    tables = defaultdict(list)
    locks = load(root / "parity.json")
    check(locks["A"]["build"] == p.UPSTREAM and locks["C"]["install"] == "standard-kvm-sequential"
          and locks["O"]["install"] == "standard-kvm-restore" and locks["O"]["candidate"] == "both",
          "wrong comparison")
    screen(root, "seq", tables)
    for n in (1,2,3):
        for arm, label in p.schedule(n):
            summarize(root / f"sample-{arm}-{n}", arm, n, label, locks[arm], tables)
    comparison(tables)
    for key, cases in trial.CASES.items():
        cell = root / ("trial-"+key)
        screen(root, key, tables)
        lock = load(cell/"lock.json")
        diag = load(root/key/"lock.json")
        check({k:v for k,v in lock.items() if k != "scripts"} == {k:v for k,v in diag.items() if k != "scripts"}
              and lock["boot"] == locks["C"]["boot"], "different gate or host")
        for label in cases:
            summarize(cell, key, 1, label, lock, tables)
    screen(root, "combined-buffered", tables)
    match = load(root / "matched.json")
    check(match["C"] == load(root / "combined-buffered/lock.json")
          and match["C"]["ram_lower"] == "buffered"
          and match["A"] == locks["A"] and match["O"]["build"] == locks["O"]["build"],
          "wrong reference or combined mode")
    groups = {"A":"upstream", "O":"previous", "C":"combined"}
    for arm,label in p.schedule(1):
        key = groups[arm]
        summarize(root / ("match-"+arm), key if arm != "A" else "A", 1, label, match[arm], tables, display=key)
    for case in p.CASES:
        rows = [r for r in tables["measurements"] if r["case"]==case and r["arm"] in groups.values()]
        check(len({r["graph"] for r in rows})==1, "different match inputs")
        ref, new = (next(r for r in rows if r["arm"]==arm) for arm in ("upstream","combined"))
        for key in ("left_elapsed_ns","right_elapsed_ns","left_total_ns","right_total_ns","write_total_ns",
                    "save_base_ns","save_writer_ns","fork_writer_ns","fork_left_ns","fork_right_ns",
                    "elapsed_ns","cpu_us","peak_B"):
            tables["matched"].append(dict(case=case,metric=key,upstream=ref[key],combined=new[key],
                ratio=new[key]/ref[key],within_5pct=100*new[key]<=105*ref[key],
                previous=next((r[key] for r in rows if r["arm"]=="previous"), None)))
    for kind, buffered in (("observe-A",True),("observe-C",False),("sparse-buffered",True),
                           ("combined-buffered",True)):
        path = root/kind/"lower.json"
        record = load(path)
        check(record["status"] == "MATCH" and record["root_io_engine"] == 2
              and record["ram_io_engine"] == (0 if buffered else 2)
              and record["buffered_ro_fds" if buffered else "direct_ro_fds"] > 0, "RAM lower mismatch")
        tables["lower"].append(dict(cell=kind, **record))
    summaries(tables)
    check(len(tables["measurements"]) == 61 and len(tables["diagnostics"]) == 96, "incomplete campaign")
    out.mkdir(parents=True,exist_ok=True)
    for name,rows in tables.items():
        dump(out/(name+".csv"),rows)


if __name__ == "__main__":
    export(Path(sys.argv[1]), Path(sys.argv[2]))
