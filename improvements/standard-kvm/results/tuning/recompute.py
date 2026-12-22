"""Re-audit stopped component, diagnostic and cost runs. No payloads or raw paths."""
from collections import defaultdict
from importlib import import_module
from pathlib import Path
from statistics import median
import json
import sys

from evaluation.workloads.runner.metrics import dump

stage = "improvements.standard-kvm."
p = import_module(stage + "scripts.parity")
old = import_module(stage + "results.parity.recompute")
timeline = import_module(stage + "results.bottlenecks.recompute")
tune = import_module(stage + "scripts.tune")
stalls = import_module(stage + "scripts.stalls")
check, load = p.check, p.load


def component(root, key):
    cell = root/key
    lock = load(cell / "lock.json")
    row = tune.inspect(cell, key, lock)
    check(row == load(cell / "component.json") and not (cell / "runtime").exists(), "component")
    folder = cell / "files/gate"
    result = load(folder / "result.json")
    ticks = []
    for line in (folder / "monitor/host-timeseries.jsonl").read_text().splitlines():
        cpu = json.loads(line)["cpu"]
        now = cpu["monotonic_ns"] - result["rollout_start_monotonic_ns"]
        if 0 < now < row["request_ns"]:
            ticks += [(now, data["ticks"]) for data in cpu["processes"].values()
                      if data["category"] == "vmm" and data["ticks"]]
    if ticks:
        row["first_vmm_cpu_sample_ns"] = ticks[0][0]
        row["quiet_pairs"] = sum(a[1] == b[1] for a, b in zip(ticks, ticks[1:]))
    return row


def screen(root, name, out):
    data = p.validate_screen(root, name)
    cell = root/name
    lock = load(cell/"lock.json")
    out["ioctls"].extend(data["ioctls"])
    for test in ("gate", "ept1"):
        folder = cell / "files" / test
        r = load(folder / "result.json")
        es = r["events"]
        snap = es[1]
        cap = snap["dax"]["capture"]
        base, = [v for v in r["evidence"]["vms"][0]["root_sources"] if v["role"] == "lower"]
        binding, = [v for v in cap["bindings"] if v["binding"] == 0]
        check(binding["identity"] == [base["device"], base["inode"]] and
              binding["generation"] == 1 and binding["slot"] == binding["kind"] == binding["offset"] == 0,
              "root base identity")
        start = r["rollout_start_monotonic_ns"] + snap["start_ns"]
        sample = min(p.report.jsonlines(folder/"monitor/host-timeseries.jsonl"),
                     key=lambda t: abs(t["monotonic_ns"] - start))
        out["mechanisms"].append(dict(arm=name, test=test, build=lock["build"], base_B=binding["length"],
            start_ns=es[0]["elapsed_ns"], elapsed_ns=r["elapsed_ns"], gap_ns=es[2]["start_ns"]-snap["end_ns"],
            base_pages=cap["base_installed_pages"], incremental_pages=cap["incremental_installed_pages"],
            read_B=r["io_delta"]["rbytes"], rios=r["io_delta"]["rios"], peak_B=r["memory_peak_bytes"],
            file_B=sample["memory_stat"]["file"], sample_delta_ns=sample["monotonic_ns"]-start))
    folder = cell/"files/ept1"
    result = load(folder/"result.json")
    counts = {e["branch_id"]: e["exit_guest_capabilities"]["native_cache"].get("standard_window_hits")
              for e in result["events"] if "exit_guest_capabilities" in e}
    if name == "window-buffered":
        check(all((int(v) > 0) == branch.startswith("pread") for branch, v in counts.items()),
              "window outside ordered read")
    for row in data["diagnostics"]:
        branch = row["order"] + row["side"]
        out["diagnostics"].append(dict(arm=name, branch=branch, phase=row["phase"],
             shared=row["shared"], ept=row["ept_pages"], mmio=row["mmio_exits"],
             single=row.get("single_resolve"), present=row.get("already_present"),
             completed=row["completed_pages"], file_read_B=row["file_read_B"],
             exit_window=counts[branch] if row["phase"]=="reread" else None))
    return lock


def summarize(cell, arm, key, label, lock, tables, sequence):
    old.summarize(cell, arm, 1, label, lock, tables, display=key)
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
    tables["intervals"].append(timeline.partition(cell/"files"/label, t))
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


def diagnostics(root, out):
    probes = root / "meta/diagnostics"
    for line in (probes/"cli-sample.txt").read_text().splitlines():
        n, key, ms = line.split()
        out["micro"].append(dict(test="loopback", sample=int(n), arm=key, ns=round(float(ms)*1e6)))
    check(len(out["micro"]) == 12, "missing dispatch samples")
    for key in ("old", "new"):
        values = load(probes/("stat-"+key))
        check(len(values) == 5, "missing stat samples")
        out["micro"].extend(dict(test="metadata", sample=n, arm=key, ns=t) for n, t in enumerate(values))
    for name in ("local", "keyboard", "publish"):
        out["components"].append(component(root, name))
    for name in ("pr-C", "lag", "baseLag"):
        cell = root/name
        lock = load(cell/"lock.json")
        _, r = p.audit(cell, "C", 0, "write", lock)
        check(not (cell/"runtime").exists() and not (cell/"prepared-caches").exists(), "remaining data")
        es = r["events"]
        row = dict(arm=name, build=lock["build"], graph=r["graph_id"], elapsed_ns=r["elapsed_ns"],
                   start_ns=es[0]["elapsed_ns"], gap_ns=es[2]["start_ns"]-es[1]["end_ns"],
                   major=r["major_faults"], read_B=r["io_delta"].get("rbytes"), peak_B=r["memory_peak_bytes"])
        if name != "pr-C":
            stats = stalls.summary(cell/"files/write", load(cell/"stall.json"))
            check(stats["samples"] > 1 and stats["gap_ns"] == row["gap_ns"], "sampler")
            channels = stats.pop("channels")
            row.update(**stats, folio=channels["folio_wait_bit_common"], blocked=channels["kvm_vcpu_block"])
        out["stalls"].append(row)
    check(len({r["graph"] for r in out["stalls"]}) == 1, "different diagnostic graphs")


def overview(out):
    old.summaries(out)
    for summary in out["summary"]:
        values = [r for r in out["measurements"] if r["arm"] == summary["arm"]]
        for key in ("gap_ns", "start_request_ns", "start_prepare_ns", "siblings_ns"):
            summary[key] = median(r[key] for r in values)
        summary["sum_elapsed_ns"] = sum(r["elapsed_ns"] for r in values)


def compare(out, name):
    for case in p.CASES:
        data = {t["arm"]: t for t in out["measurements"] if t["case"] == case and t["series"] == "final"}
        for metric in ("left_elapsed_ns", "right_elapsed_ns", "left_total_ns", "right_total_ns",
                       "write_io_ns", "write_fsync_ns", "write_total_ns", "save_base_ns", "save_writer_ns",
                       "fork_writer_ns", "fork_left_ns", "fork_right_ns", "siblings_ns", "start_ns", "gap_ns",
                       "elapsed_ns", "peak_B", "cpu_us", "read_B"):
            a, b, c = (data["final-"+key][metric] for key in ("A", "combined", name))
            out["comparison"].append(dict(case=case, metric=metric, upstream=a, combined=b, candidate=c,
                ratio_A=c/a if a else None, ratio_combined=c/b if b else None,
                within_5pct_A=100*c<=105*a, within_5pct_combined=100*c<=105*b))


def export(root, dest):
    out = defaultdict(list)
    check(not list(root.glob("*/runtime")) and not list(root.glob("*/prepared-caches")), "still active")
    diagnostics(root, out)
    arms = ["combined-buffered", "window-buffered", "tuned-buffered", "base-buffered"]
    screens = {name: screen(root, name, out) for name in arms[1:]}
    costs(root, "screen", arms, ["pread", "shuffle"], out, screens)
    costs(root, "final", ["A","combined-buffered","tuned-buffered"], list(p.CASES), out, screens)
    for key in ("combined-buffered", "tuned-buffered"):
        check(load(root/"screen.json")["locks"][key] == load(root/"final.json")["locks"][key],
              "drift across series")
    compare(out, "tuned")
    overview(out)
    check(len(out["measurements"]) == 23 and len(out["saves"]) == 46 and len(out["forks"]) == 69
          and len(out["diagnostics"]) == 48, "missing samples")
    dest.mkdir(parents=True, exist_ok=True)
    for name, rows in out.items():
        dump(dest/(name+".csv"), rows)


if __name__ == "__main__":
    export(Path(sys.argv[1]), Path(sys.argv[2]))
