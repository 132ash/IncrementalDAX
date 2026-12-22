"""Revalidate the independent diagnostics and all arms, including slow cases."""
from collections import defaultdict
from importlib import import_module
import hashlib
import json
from pathlib import Path
import sys

from evaluation.workloads.runner.metrics import dump

history = import_module("improvements.standard-kvm.results.tuning.recompute")
p = history.p
ARMS = ["A", "swift-buffered", "slim-buffered", "holes-buffered"]


ORDER = ["placement-buffered", "slim-buffered", "A"]
ORDER_SCRIPTS = "acdda60835c2c87487aef0e248fd5ed0ac283d779735c93482821373ae8ea65a"


def zero(folder, result):
    rows = p.report.jsonlines(folder / "host-source.jsonl")
    live = {r["pid"]: r["anonymous_zero_bytes"] for r in rows if r["stage"] == "ready"}
    for r in rows:
        p.check(live[r["pid"]] == r["anonymous_zero_bytes"] and
                (not r["cold"] or not live[r["pid"]]), "inconsistent VMM ZERO mapping")
    ids = {v["sandbox_id"]: v["pid"] for v in result["evidence"]["vms"]}
    sources = {}
    for e in result["events"]:
        if e["kind"] == "SNAPSHOT":
            sources[e["snapshot_id"]] = e["timing"]["ram_zeroed_bytes"]
        if e["kind"] == "FORK":
            cap = sources[e["snapshot_id"]]
            actual = live[ids[e["sandbox_id"]]]
            p.check(0 <= actual <= cap and actual % 4096 == 0, "overlapping ZERO ranges")
            yield dict(branch=e["branch_id"], eligible_B=cap, mapped_B=actual)


def diagnostics(root, out):
    locks = {}
    for arm in ("quick", "lean", "swift", "holes", "slim", "placement"):
        name = arm + "-buffered"
        cell = root / name
        data = p.validate_screen(root, name)
        locks[name] = lock = p.load(cell / "lock.json")
        for label in ("gate", "ept1"):
            folder = cell / "files" / label
            r = p.load(folder / "result.json")
            rows = list(zero(folder, r)) if arm == "holes" else []
            out["diagnostics"].append(dict(arm=arm, case=label, graph=r["graph_id"],
                build=lock["build"], kernel=r["guest_kernel_sha256"], request_ns=r["lifecycle"][0]["start_request_ns"],
                start_ns=r["events"][0]["elapsed_ns"], first_save_ns=r["events"][1]["create_ns"],
                elapsed_ns=r["elapsed_ns"], private=sum(t["external_private"] for t in data["ioctls"]),
                lost=sum(t["lost"] for t in data["ioctls"]),
                mapped_B=max((t["mapped_B"] for t in rows), default=None)))
        for r in data["diagnostics"]:
            if r["side"] == "R":
                out["reads"].append(dict(arm=arm, **{k:r[k] for k in
                    ("order", "phase", "shared", "ept_pages", "completed_pages", "file_read_B")}))
    return locks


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


# The two gate batches straddle addition of the slim and holes selectors.
# Pin each runner set independently. Timed arms share one runner within each series.
FIRST = "e572e0ed3cee0f412c20207b5b369ec754503d14f10abcdd614ebb184d27b03a"
FINAL = "7f812db29a8c1b64c709b0ebef1117aeaa9b16be9329737ca941a94cc3e76f8b"


def scripts(lock):
    return hashlib.sha256(json.dumps(lock["scripts"], sort_keys=True).encode()).hexdigest()


def gap_samples(folder, row):
    """Only compare samples entirely inside the post-save guest check."""
    receipt = p.load(folder / "result.json")
    origin = receipt["rollout_start_monotonic_ns"]
    boot, save, retire = receipt["events"][:3]
    start, end = origin + save["end_ns"], origin + retire["start_ns"]
    parent, = [v for v in receipt["evidence"]["vms"] if v["sandbox_id"] == boot["sandbox_id"]]
    p.check(parent["cold"] and boot["branch_id"] == save["branch_id"] == retire["branch_id"] == "base"
            and end - start == row["gap_ns"], "wrong cold VM or gap")
    samples = []
    for sample in p.report.jsonlines(folder / "monitor/host-timeseries.jsonl"):
        cpu = sample["cpu"]
        if not (start < cpu["monotonic_ns"] < end and start < sample["monotonic_ns"] < end):
            continue
        vmm, = [item for key, item in cpu["processes"].items()
                if key.split(":")[0] == str(parent["pid"]) and item["category"] == "vmm"]
        p.check(not cpu["errors"] and vmm["in_cgroup"] and cpu["clock_ticks"] == 100, "invalid gap sample")
        samples.append((cpu["monotonic_ns"], vmm["ticks"], cpu["cgroup"]["usage_usec"],
                        cpu["cgroup"]["throttled_usec"], sample["memory_stat"]["pgmajfault"]))
    result = dict(arm=row["arm"], case=row["case"], gap_ns=end-start, samples=len(samples),
                  sampled_ns=None, parent_ticks=None, cpu_us=None, throttled_us=None, major=None)
    if len(samples) > 1:
        delta = [last-first for first, last in zip(samples[0], samples[-1], strict=True)]
        p.check(delta[0] > 0 and min(delta) >= 0, "sample counters regressed")
        result.update(zip(("sampled_ns", "parent_ticks", "cpu_us", "throttled_us", "major"), delta, strict=True))
    return result


def costs(root, locks, out, sequence, arms):
    entry = p.load(root / (sequence + ".json"))
    p.check(entry["arms"] == arms and entry["labels"] == list(p.CASES), "schedule")
    base = entry["locks"]["A"]
    p.check(base["build"] == p.UPSTREAM and base == p.load(root/"sameboot.json")["locks"]["A"],
            "upstream build")
    runner = ORDER_SCRIPTS if sequence == "order" else FINAL
    graphs = {t["case"]: t["graph"] for t in out["measurements"]}
    for i, key in enumerate(arms):
        lock = entry["locks"][key]
        cell = root / f"{sequence}-{i}"
        p.check(lock == p.load(cell / "lock.json") and lock["fixture"] == base["fixture"]
                and lock["boot"] == base["boot"], "timing drift")
        if key != "A":
            p.check(scripts(lock) == runner and lock == dict(locks[key], scripts=lock["scripts"]),
                    "gate configuration or cost scripts")
        for label in p.CASES:
            t = history.summarize(cell, "A" if key == "A" else "C", sequence + "-" + key.removesuffix("-buffered"),
                                  label, lock, out, sequence)
            p.check(graphs.setdefault(label, t["graph"]) == t["graph"], "different workloads")
            folder = cell / "files" / label
            out["gaps"].append(gap_samples(folder, t))
            info = p.load(folder / "actions.json")["info"]
            writer = info["writer"]["write"]
            t.update(writer_minor=writer["minor"], writer_major=writer["major"])
            if key == "placement-buffered":
                events = p.load(folder / "result.json")["events"]
                for e in events:
                    if e["kind"] == "SNAPSHOT":
                        cap = e["dax"]["capture"]
                        counter = cap["freeze_io"][0]
                        out["storage"].append(dict(case=label, branch=e["branch_id"],
                             **{k: counter[k] for k in ("reads", "read_bytes", "read_ns", "writes",
                                "write_bytes", "write_ns", "sync_ns")}, handoff_ns=cap["handoff_ns"]))
            if key == "holes-buffered":
                for row in zero(folder, p.load(folder / "result.json")):
                    out["zero"].append(dict(case=label, **row))
            if key != "A":
                for branch in ("base", "writer"):
                    segments = info[branch]["sources"]["tiny"]
                    end = 0
                    for start, count, block, slot, offset in segments:
                        p.check(start == end and count > 0 and slot and offset % 4096 == 0, "bad range")
                        end += count
                    p.check(end == 1024, "short version")
                    out["layout"].append(dict(arm=t["arm"], case=label, branch=branch,
                         runs=len(segments), longest=max(r[1] for r in segments),
                         single=sum(r[1] == 1 for r in segments)))


def main(root, dest):
    out = defaultdict(list)
    locks = diagnostics(root, out)
    p.check(scripts(locks["placement-buffered"]) == ORDER_SCRIPTS, "placement gate scripts")
    for key in ARMS[1:]:
        p.check(scripts(locks[key]) == (FINAL if key in ARMS[2:] else FIRST), "gate scripts")
    for key in ("lean", "quick"):
        p.check(scripts(locks[key + "-buffered"]) == FIRST, "single gate scripts")
    costs(root, locks, out, "sameboot", ARMS)
    costs(root, locks, out, "order", ORDER)
    history.overview(out)
    compare(out)
    dest.mkdir()
    for key in ("diagnostics", "reads", "zero", "layout", "storage", "measurements", "summary", "comparison", "gaps"):
        dump(dest / (key + ".csv"), out[key])
        print(key, len(out[key]))


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
