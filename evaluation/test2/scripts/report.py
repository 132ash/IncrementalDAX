"""Recompute the sweep from closed receipts. A partial run has no effective throughput."""
import json
import os
import platform
from pathlib import Path

from evaluation.setup.experiment import readiness
from evaluation.workloads.runner import audit, evidence, metrics, ram_verify
from evaluation.workloads.runner.events import check
from .inputs import ARMS, BUILDS, CAP, CPUS, GIB, MIX, TEST
from zero_residency import audit_zero_residency

LEVELS = (1, 2, 4, 6, 8, 10)
read = evidence.read


def next_level(rows):
    """Ascending until first failure. A gap of two has just one interior integer."""
    if not rows:
        return 1
    failed = [r["n"] for r in rows if not r["passed"]]
    passed = max((r["n"] for r in rows if r["passed"]), default=0)
    if failed:
        return passed + 1 if min(failed) > passed + 1 else None
    return next((n for n in LEVELS if n > passed), None)


def normalized_p95(times, baseline):
    check(len(times) == len(baseline) == 16 and min(*times, *baseline) > 0, "incomplete baseline")
    return metrics.percentile([a/b for a, b in zip(times, baseline)], .95)


def validate_graph(path, graph, system, slot):
    result = read(path / "result.json")
    check(result["graph_id"] == graph["digest"] and result["run_id"] == slot["run_id"]
          and result["status"] == "PASS" and result["variant"] == ARMS[system]
          and result["build_id"] == BUILDS[system] and result["wait"] == "zero" and not result["reclaim"]
          and 0 < result["elapsed_ns"] <= slot["end_ns"] - slot["start_ns"], "wrong graph or configuration")
    vms = result["evidence"]["vms"]
    check(len(result["ksm"]) == len(vms) == len(result["sandbox_ids"])
          and all(k["ksm_merge_any"] == "no" and k["ksm_mergeable"] == "no" for k in result["ksm"])
          and all(v["vcpu"] == 1 and v["memory_mib"] == 4096 and v["body_direct_io"]
                  and v["free_page_reporting"] and v["broker"] == (system != "A") for v in vms),
          "different VM policy")
    evidence.paths(path, graph, result)
    if system == "A":
        audit.check_upstream_bpo(result)
    else:
        audit.check_policy(result, ARMS[system])
        check(list(audit.readbacks(result)), "missing guest switch readback")
    return result


def vm_samples(path, lo, hi):
    """Time-weight live Firecracker counts between full admission and drain."""
    prev = start = None
    peak = full_peak = covered = integral = 0
    with path.open() as stream:
        for row in map(json.loads, stream):
            t = row["monotonic_ns"]
            count = sum(p["category"] == "vmm" and p["in_cgroup"] for p in row["cpu"]["processes"].values())
            full_peak = max(full_peak, count)
            if lo <= t <= hi:
                peak = max(peak, count)
            if prev is not None:
                dt = max(0, min(t, hi) - max(prev, lo))
                integral += dt * last
                covered += dt
            else:
                start = row["pressure_us"]["cpu"]["some"]
            prev, last = t, count
    check(start is not None and covered == hi - lo, "uncovered VM interval")
    return dict(vm_mean=integral / covered if covered else None, vm_peak=peak if covered else None,
                vm_peak_all=full_peak, cpu_some_us=row["pressure_us"]["cpu"]["some"] - start)


def summarize(out, selected, system, n, baseline=None, *, smoke=False):
    r = read(out / "batch.json")
    ready = read(out / "ready.json")
    samples = ready["samples"][-21:]
    check(ready["free"] >= 100 * GIB and ready["cpus"] == list(CPUS) and ready["node"] == 0
          and len(samples) == 21 and all(readiness.quiet(a, b) for a, b in zip(samples, samples[1:])),
          "missing admission evidence")
    audit_zero_residency(out, r)
    evidence.clean(r["cleanup"])
    keys = list(MIX[:2] if smoke else MIX * 4)
    slots, ok = r["slots"], r["status"] == "COMPLETE"
    check(r["system"] == system and r["build_id"] == BUILDS[system] and r["n"] == n
          and r["limits"] == {"memory.max": CAP * GIB, "memory.swap.max": 0}
          and r["smoke"] == smoke and r["order"] == keys and [s["key"] for s in slots] == keys[:len(slots)]
          and r["cleanup"]["released"] and r["cleanup"]["cgroup_removed"] and "close_error" not in r,
          "unexpected schedule, budget or release")
    check((ok and len(slots) == len(keys) and r["service_alive"] and not r["events"]["oom_kill"]
           and not r["cleanup"]["handles"] and all(s["status"] == "PASS" for s in slots))
          or (r["status"] == "OOM" and r["events"]["oom_kill"])
          or (r["status"] == "TIMEOUT" and any(s.get("timeout") for s in slots)),
          "unexplained failure, inspect private receipt")
    check(len(set(s["run_id"] for s in slots)) == len(slots), "duplicate graph run")
    sids, snapshots, tokens, saves, times, tools = set(), set(), set(), [], [], []
    branches = changed = 0
    for i, slot in enumerate(slots):
        start = slot["start_ns"]
        check(start <= slot["end_ns"] <= r["end_ns"]
              and sum(s["end_ns"] > start for s in slots[:i]) < n
              and (not i or start >= slots[i-1]["start_ns"] + (4.95e9 if i < n else 0)), "invalid admission")
        if slot["status"] != "PASS":
            continue
        graph = selected[slot["key"]]
        result = validate_graph(out / slot["path"], graph, system, slot)
        times.append(result["elapsed_ns"])
        check(sids.isdisjoint(result["sandbox_ids"]), "shared sandbox")
        sids.update(result["sandbox_ids"])
        roots = {c["isolation"]["token"] for c in result["guest_capabilities"]}
        check(tokens.isdisjoint(roots), "guest marker shared between graphs")
        tokens.update(roots)
        ops = {p["id"]: p["ops"] for wave in graph["waves"] for p in wave["paths"]}
        for e in result["events"]:
            if e["kind"] == "TOOL":
                tools.append(e["elapsed_ns"] / 1e6)
                changed += e["raw_feedback_id"] != ops[e["branch_id"]][e["index"]]["expected"]
            if e["kind"] == "VERIFY":
                branches += 1
            if e["kind"] == "SNAPSHOT":
                check(e["snapshot_id"] not in snapshots, "shared snapshot")
                snapshots.add(e["snapshot_id"])
                saves.append(e)
    if ok and system != "A":
        proof = read(out / "ram-verified.json")
        check(all(proof[k] == v for k, v in ram_verify.catalog(saves).items()), "mixed RAM proof")
    if ok:
        check((len(tools), branches) == ((166, 17) if smoke else (1492, 108)), "different work denominator")
    wall = (r["end_ns"] - r["rollout_start_monotonic_ns"]) / 1e9
    lo = slots[n-1]["start_ns"] if len(slots) >= n else r["end_ns"]
    hi = min((s["end_ns"] for s in slots if s["end_ns"] > slots[-1]["start_ns"]), default=r["end_ns"])
    counts = vm_samples(out / "monitor/host-timeseries.jsonl", lo, max(lo, hi))
    check(not ok or counts["vm_peak"] and (not smoke or slots[1]["start_ns"] < slots[0]["end_ns"]),
          "no simultaneous VM samples")
    p = r["pressure"]
    p95 = None
    if ok and not smoke:
        p95 = normalized_p95(times, times if n == 1 else baseline)
    passed = ok and (smoke or p95 <= 2)
    return dict(system=system, n=n, passed=passed, outcome="PASS" if passed else "SLO" if ok else r["status"],
                graphs=len(times), branches=branches, tools=len(tools), raw_different=changed, seconds=wall,
                graphs_hour=len(times)*3600/wall if ok else None, branches_min=branches*60/wall if ok else None,
                graph_p95_ratio=p95, tool_p95_ms=metrics.percentile(tools, .95) if ok else None,
                **counts, peak_gib=r["peak_bytes"]/GIB, cap_hits=r["events"]["max"], oom=r["events"]["oom"],
                oom_kill=r["events"]["oom_kill"], pgscan=p["pgscan"], refault_file=p["workingset_refault_file"],
                memory_some_us=p["some_us"], memory_psi_pct=p["some_us"]/wall/10000,
                cpu_psi_pct=counts["cpu_some_us"]/wall/10000), times


def publish(base, selected, rows, smoke):
    out = TEST / "results"
    out.mkdir(exist_ok=True)
    meta = dict(batch=base.name, builds=BUILDS, kernel=platform.release(), numa=0, cpus=CPUS,
                cpu=next(v.split(":")[1].strip() for v in Path("/proc/cpuinfo").read_text().splitlines()
                         if v.startswith("model name")), memory_gib=CAP, swap=0, ksm=False,
                guest=dict(vcpu=1, mib=4096), graphs={k:dict(digest=g["digest"],image=g["input"]["spec"]["image"]["digest"])
                                                       for k, g in selected.items()}, order=MIX*4, smoke=smoke)
    (out / "source.json").write_text(json.dumps(meta, indent=2) + "\n")
    metrics.dump(out / "density_sweep.csv", sorted(rows, key=lambda r: (r["system"], r["n"])))
    from .plot import figure
    figure(rows, out / "density.pdf")
    os.chown(out, TEST.stat().st_uid, TEST.stat().st_gid)
    out.chmod(0o755)
    for path in (out / "source.json", out / "density_sweep.csv", out / "density.pdf"):
        os.chown(path, TEST.stat().st_uid, TEST.stat().st_gid)
        path.chmod(0o644)
