"""Reconcile private light-monitor receipts and emit only timing, counts and digests."""
from collections import Counter, defaultdict
from pathlib import Path
import sys

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import blocks, dump, metrics, percentile
from evaluation.workloads.runner.waves import duration, monitor, timeline
from .audit import BUILDS, CAPS, GRAPHS, ORDER, digest, pair, read, rows, xarray

COSTS = ("seconds", "peak_gib", "gib_s", "avg_gib")


def quantiles(tables, meta, category, seq, key):
    valid = [v for v in seq if v.get(key) is not None]
    if not valid:
        return
    values = [v[key] for v in valid]
    slow = max(valid, key=lambda v:v[key])
    tables["distribution"].append(dict(meta, category=category, metric=key.removeprefix(meta["arm"]+"_"), n=len(valid),
        p50=percentile(values, .5), p95=percentile(values, .95), maximum=slow[key],
        wave=slow["wave"], branch=slow["branch"], index=slow.get("index")))


def distributions(tables, meta):
    for category in ("starts", "saves", "restores", "capture"):
        seq = [v for v in tables[category] if (v["graph"], v["arm"]) == (meta["graph"], meta["arm"])]
        for source in (("initial", "restored") if category == "saves" else (None,)):
            selected = [v for v in seq if not source or v["source"] == source]
            if selected:
                for key in selected[0]:
                    if key.endswith(("_ms", "_B", "_pages")):
                        quantiles(tables, meta, category + ("_"+source if source else ""), selected, key)


def actions(tables, name, arms):
    groups = defaultdict(list)
    for key in sorted(arms["A"]["actions"]):
        wave, branch, index = key
        events = [arms[a]["actions"][key][0] for a in "AC"]
        left, right = events
        check(("restore_to_first_ns" in left) == ("restore_to_first_ns" in right), "first TOOL mismatch")
        kind = "FIRST_TOOL" if "restore_to_first_ns" in left else left["kind"]
        rec = dict(graph=name, wave=wave, branch=branch, index=index, kind=kind)
        action = arms["A"]["actions"][key][1]
        if action in xarray.PROBES:
            tables["probes"].append(dict(rec, action=action, A_exit=left["exit_code"], C_exit=right["exit_code"],
                                        A_sha256=left["feedback_id"], C_sha256=right["feedback_id"]))
        for arm, e in zip("AC", events):
            rec.update({arm+"_exit":e["exit_code"], arm+"_ms":duration(e),
                        arm+"_read_B":blocks(e, "read"), arm+"_write_B":blocks(e, "write")})
        rec["delta_ms"] = rec["C_ms"] - rec["A_ms"]
        groups[kind].append(rec)
        tables["actions"].append(rec)
    for kind, seq in groups.items():
        gap = max(seq, key=lambda v:abs(v["delta_ms"]))
        row = dict(graph=name, kind=kind, n=len(seq), max_gap_wave=gap["wave"], branch=gap["branch"],
                   index=gap["index"], delta_at_max_ms=gap["delta_ms"])
        for arm in "AC":
            codes = Counter(v[arm+"_exit"] for v in seq)
            row[arm+"_exit_counts"] = " ".join(f"{c}×{n}" for c, n in sorted(codes.items()))
            row[arm+"_sum_ms"] = sum(v[arm+"_ms"] for v in seq)
            quantiles(tables, dict(graph=name, arm=arm), kind, seq, arm+"_ms")
        tables["groups"].append(row)


def costs(tables, name, arms):
    row = dict(graph=name, order=ORDER[name], cap_gib=CAPS[name])
    for arm, data in arms.items():
        meta = dict(graph=name, arm=arm)
        r = data["r"]
        m = metrics(r)
        check(m["cap_gib"] == CAPS[name] and ("rbytes" in r["io_delta"] and "wbytes" in r["io_delta"]),
              "missing budget or host I/O")
        detail = monitor(tables, meta, data, rows(data["folder"] / "monitor/host-timeseries.jsonl"))
        for key in COSTS:
            row[arm+"_"+key] = m[key]
        row[arm+"_elapsed_ns"] = r["elapsed_ns"]
        row[arm+"_peak_B"] = r["memory_peak_bytes"]
        row[arm+"_peak_pct"] = 100*m["peak_gib"]/CAPS[name]
        row[arm+"_peak_live"] = m["live"]
        row[arm+"_peak_snapshots"] = m["held"]
        fields = ("some_us", "full_us", "pgscan", "pgsteal", "workingset_refault_file", "cap_hits", "oom",
                  "oom_kill", "major", "cpu_s", "read_mib", "write_mib", "tool_root_read_mib",
                  "tool_root_write_mib", "action_root_read_mib", "action_root_write_mib")
        tables["resources"].append(dict(meta, **detail, **{k:m[k] for k in fields}))
        timeline(tables, meta, data)
        distributions(tables, meta)
    for k in COSTS:
        a, c = row["A_"+k], row["C_"+k]
        row["delta_"+k] = c - a
        row["pct_"+k] = (c/a-1)*100 if a else "无"
    tables["graphs"].append(row)
    actions(tables, name, arms)


def receipts(tables, name, arm, data):
    folder, r, cold = data["folder"], data["r"], data["cold"]
    cell = folder.parents[2]
    prep = read(cell / "prep/prepared.json")
    conversion = read(folder / "conversion.json")
    check(conversion["replay"]["convert_matches"] == 0 and
          (arm == "A" or conversion["same_native_base"]), "unexpected image conversion")
    expected = "".join(f"{digest(p)}  {p.relative_to(folder)}\n" for p in sorted(folder.rglob("*.json*")))
    check((folder / "receipts.sha256").read_text() == expected, "receipt changed")
    events = r["events"]
    counts = Counter(e["kind"] for e in events)
    server = read(folder / "service-identity.json")
    check(server["ready"] and server["pid"] == r["evidence"]["services"]["server"]["pid"]
          and server["identity"]["boot_id"] == prep["flush_audits"][0]["boot_id"], "service identity")
    meta = dict(graph=name, arm=arm)
    counters = data["counters"].values()
    tables["correctness"].append(dict(meta, status=r["status"], wait=r["wait"], events=len(events),
        **{kind:counts[kind] for kind in ("START","FORK","TOOL","WAIT","SCORE","VERIFY","ARTIFACT",
                                         "SNAPSHOT","RETIRE","RETAIN","RELEASE")},
        score_ok=sum(e["passed"] for e in events if e["kind"] == "SCORE") if counts["SCORE"] else None,
        verify_ok=sum(e["passed"] for e in events if e["kind"] == "VERIFY") if counts["VERIFY"] else None,
        feedback=len(data["actions"]), to_first=sum("restore_to_first_ns" in e for e in events),
        inherited_after_exit=counts["FORK"], guest_checked=len(r["evidence"]["vms"]),
        private_calls=sum(sum(s["private"]) for s in counters) if arm == "C" else None,
        restore_prefault_B=sum(s["restore"][1] for s in counters if s["restore"]) if arm == "C" else None,
        verified_ram_B=read(folder / "ram-verified.json")["verified_bytes"] if arm == "C" else None,
        open_snapshots=r["service_cleanup"]["unreleased_snapshot_count"],
        open_sandboxes=len(r["service_cleanup"]["unreleased_sandbox_handles"]),
        forced_stop=r["service_cleanup"]["forced_stop"]))
    tables["receipts"].append(dict(meta, graph_sha256=r["graph_id"], result_sha256=digest(folder/"result.json"),
        evidence_sha256=digest(folder/"receipts.sha256"), prep_sha256=digest(cell/"prep/prepared.json"),
        cold_sha256=digest(folder/"pre-run-backing-residency.json"), build_id=r["build_id"],
        image_sha256=r["image"]["digest"].split(":")[1], input_digest=r["input_digest"],
        series_sha256=digest(folder / "monitor/host-timeseries.jsonl")))
    tables["boundaries"].append(dict(meta, task_prepare_ns=prep["image_prewarm_elapsed_ns"],
        flush_delta=prep["flush_audits"][0].get("flush_delta"), cache_reused=r["image_cache_reused"],
        lookup_ns=r["image_prewarm_elapsed_ns"], replay_convert_matches=conversion["replay"]["convert_matches"],
        cold_ns=cold["checked_ns"]-cold["started_ns"], files=len(cold["files"]), cold_B=cold["resident_bytes"],
        pre_wave_ns=data["waves"][0]["begin"], service_close_ns=r.get("service_close_ns")))


def inputs(tables, root):
    for arm, build in BUILDS.items():
        manifest = root / (arm + ".manifest.json")
        record = read(manifest)
        check(record["build_id"] == build, "wrong manifest")
        tables["builds"].append(dict(arm=arm, build_id=build, manifest_sha256=digest(manifest),
            **{k+"_sha256":v["sha256"] for k, v in record["artifacts"].items()}))
    expected = {name+".json" for name in ORDER} | {task+".input.json" for task in ("xarray", "django", "ruff")}
    for line in (root / "inputs.sha256").read_text().splitlines():
        sha, rel = line.split("  ")
        filename = Path(rel).name
        check(filename in expected and sha == digest(GRAPHS / filename), "unlocked graph file")
        expected.remove(filename)
        tables["inputs"].append(dict(file=filename, sha256=sha))
    check(not expected, "missing graph or task")
    _, segments, _, hashes = xarray.trace()
    tables["inputs"].append(dict(file="xarray/task.json", sha256=xarray.TASK))
    tables["inputs"].append(dict(file="xarray/rollouts.json", sha256=xarray.ROLLOUTS))
    checked = set()
    for line in (root / "xarray.tsv").read_text().splitlines():
        name, count, sha = line.split("\t")
        check(name not in checked and sha == hashes[name] and int(count) == len(segments[name]), "changed TSV")
        checked.add(name)
        tables["inputs"].append(dict(file=name+"/actions.tsv", sha256=sha, actions=count))
    check(checked == set(segments), "missing TSV")
    for task in ("xarray", "django", "ruff"):
        sha = digest(root / (task+".manifest.json"))
        check("sha256:"+sha == read(GRAPHS / (task+".input.json"))["spec"]["image"]["digest"], "image digest")


def host(tables, root, name, arm):
    def sample(path):
        lines = path.read_text().splitlines()
        check(lines[1:3] == (root/"baseline.host").read_text().splitlines()[1:3]
              and lines[7] == "always [madvise] never" and lines[8].split() == ["24", "schedutil"],
              "boot or host configuration changed")
        return lines

    start, end = [sample(root / f"{name}-{arm}.{edge}.host") for edge in ("start", "end")]
    tables["host"].append(dict(graph=name, arm=arm, start=start[0], end=end[0],
        free_start_B=start[9], free_end_B=end[9], load1_start=start[3].split()[0], load1_end=end[3].split()[0],
        **{k+"_some_us":int(end[i].split("=")[-1])-int(start[i].split("=")[-1])
           for k, i in (("cpu",10), ("io",12), ("memory",14))}))
    for suffix in ("", "-final"):
        release = read(root / f"{name}{suffix}.release.json")
        check(release["label"] == name+suffix and not any(release[k] for k in
              ("new_ublk", "cgroup", "alias", "maps", "mounts", "process", "fd")), "unreleased resources")


def reconcile(tables):
    check({g["graph"] for g in tables["graphs"]} == set(ORDER), "incomplete series")
    check(len({r["result_sha256"] for r in tables["receipts"]}) == 10, "duplicate result")
    check(all(x["end"] <= y["start"] for x, y in zip(tables["host"], tables["host"][1:])),
          "unexpected order")
    check({p["action"] for p in tables["probes"]} == set(xarray.PROBES), "probe coverage")
    for a in "AC":
        receipts = [r for r in tables["receipts"] if r["arm"] == a]
        check(len({r["prep_sha256"] for r in receipts}) == 3, "changed preparation")
        rows_arm = [r for r in tables["correctness"] if r["arm"] == a]
        for field, expected in (("TOOL",413), ("START",8), ("SNAPSHOT",23), ("FORK",72),
                                ("to_first",70), ("RETIRE",80), ("RELEASE",23)):
            check(sum(r[field] for r in rows_arm) == expected, "wrong total " + field)
        check(Counter(r["source"] for r in tables["saves"] if r["arm"] == a)
              == {"initial":8, "restored":15}, "save population")
        check({(r["graph"],r["branch"]) for r in tables["restores"]
               if r["arm"] == a and r["to_first_ms"] is None}
              == {("ruff-patr-long","g5r0"), ("ruff-patr-long","g5r1")}, "first tool coverage")


def main(root, output):
    tables = defaultdict(list)
    inputs(tables, root)
    seen = set()
    for name in ORDER:
        arms = pair(root, name)
        for arm, data in arms.items():
            r = data["r"]
            for key in ("run_id", "runtime"):
                check((key, r[key]) not in seen, "reused service or run")
                seen.add((key, r[key]))
            host(tables, root, name, arm)
            receipts(tables, name, arm, data)
        costs(tables, name, arms)
    reconcile(tables)
    output.mkdir(parents=True, exist_ok=False)
    for name, records in tables.items():
        dump(output / (name + ".csv"), records)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python3 -m improvements.agent-rollout.scripts.report PRIVATE_BATCH NEW_OUTPUT")
    main(Path(sys.argv[1]), Path(sys.argv[2]))
