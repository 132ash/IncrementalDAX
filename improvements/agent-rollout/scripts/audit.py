"""Offline validation of the single ordered, zero-wait rollout series."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from evaluation.workloads import xarray
from evaluation.workloads.runner import audit, metrics, ram_verify
from evaluation.workloads.runner.engine import observable
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.workloads.runner.vm import damon, dax_evidence, flush_audit, host_source, ram

ORDER = {"xarray-bpo": "AC", "django-patr": "CA", "django-tvcache": "AC",
         "ruff-bpo": "CA", "ruff-patr-long": "AC"}
BUILDS = {"A": "002da4204b68c0ffec622781b89351c94a6370b74fff475337831c7c05358f4b",
          "C": "83b89b9a993dbbed6d71ffa387da8b0dfbfc765fa345efb36486eabffc2c8c33"}


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    with path.open() as stream:
        return [json.loads(line) for line in stream]


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def clean(record):
    check(record["credentials_removed"] and not any(record[k] for k in
          ("forced_stop", "processes", "errors", "mounts", "ublk")), "service not clean")


def source_policy(folder, vms=None):
    records = rows(folder / "host-source.jsonl")
    expected = {v["pid"]: v["cold"] for v in vms} if vms else {records[0]["pid"]: True}
    check(Counter((v["pid"], v["stage"]) for v in records) ==
          Counter((pid, stage) for pid in expected for stage in ("ready", "exit")), "VMM coverage")
    for row in records:
        cold = expected[row["pid"]]
        check(row["cold"] == cold and row["mode"] == "off" and row["standard_prefault"] == "ahead"
              and row["restore_order"] == "longest" and not any(row["stats"]["private"]), "VMM policy")
        host_source.validate("off", cold, row)
        host_source.handoff_reads(row, cold, row["stage"])
    return {v["pid"]: v["stats"] for v in records if v["stage"] == "exit"}


def environment(cell, folder, name, arm, graph, r):
    spec = graph["input"]["spec"]
    target = read(cell / "target.json")
    prep = read(cell / "prep/prepared.json")
    installed = read(folder / "prepared-cache.json")
    request = read(folder / "request.json")
    manifest = read(cell.parent / f"{arm}.manifest.json")
    check(r["status"] == "PASS" and r["variant"] == arm and r["rollout_started"]
          and r["graph_id"] == graph["digest"] and r["input_digest"] == graph["input"]["input_digest"]
          and r["image"] == spec["image"] and request["workload"] == graph["input"]
          and r["build_id"] == BUILDS[arm] == manifest["build_id"] == prep["spec"]["build_id"]
          and r["guest_kernel_sha256"] == manifest["artifacts"]["kernel"]["sha256"], "input or build")
    check(r["wait"] == "zero" and r["monitor_profile"] == "light" and r["interval_seconds"] == .1
          and r["guest_cache_policy"] == "natural" and r["fair"] and not r["switches"]
          and not r["reclaim"] and not r.get("source_trace") and not r["observer_elapsed_ns"]
          and not (folder / "fork-timeline.jsonl").exists()
          and r["memory_limits"] == {"memory.max": str(int(CAPS[name] * metrics.G)), "memory.swap.max": "0"}
          and all(not r[field][k] for k in ("oom", "oom_kill") for field in ("memory_events", "cg_events")),
          "policy or OOM")
    cleanup = r["service_cleanup"]
    clean(cleanup)
    clean(prep["cleanup"])
    check(cleanup["verified"] and not any(cleanup[k] for k in
          ("source_fds", "unexpected_vms", "unreleased_sandbox_handles", "unreleased_snapshot_count")),
          "leaked handles")
    check(not target["drop_host_caches"] and r["require_prepared"] and r["image_cache_reused"]
          and r["prepared_cache_verified"] and installed["image_cache_reused"]
          and prep["root"] == r["prepared_cache_root"] and prep["spec"] == installed["spec"]
          and prep["spec"]["guest_kernel_sha256"] == r["guest_kernel_sha256"]
          and prep["spec"]["images"] == [spec["image"]["reference"]]
          and prep["flush_audits"] == r["evidence"]["flush_audits"], "cache or flush mismatch")
    load_asb_runtime()
    from zero_residency import audit_zero_residency
    cold = audit_zero_residency(folder, r)
    audit.check_policy(r, arm)
    effective = r["effective"]
    check(all(effective[k] is True for k in ("upper_direct_io", "lower_direct_io", "body_direct_io",
              "free_page_reporting", "damon", "vmm_direct")) and not effective["ksm"]
          and not effective["allow_internet_access"], "VM configuration")
    services = r["evidence"]["services"]
    vms = r["evidence"]["vms"]
    install = Path(services["server"]["executable"]).parents[2]
    check(install.parts[-2:] == (("fair", "upstream") if arm == "A" else ("standard-kvm-wake", "integrated"))
          and all(Path(s["executable"]) == install / manifest["artifacts"][k]["path"]
                  for k, s in services.items())
          and all(v["vcpu"] == 2 and v["memory_mib"] == 8192 and
                  all(Path(v[k]) == install / manifest["artifacts"][k]["path"] for k in ("kernel", "tools"))
                  for v in vms), "wrong installation or VM size")
    ksm = r["vmm_ksm_states"]
    check({(v["pid"], v["sandbox_id"]) for v in vms} == {(v["pid"], v["sandbox_id"]) for v in ksm}
          and all(v["ksm_mergeable"] == v["ksm_merge_any"] == "no" and not int(v["ksm_merging_pages"])
                  for v in ksm), "VMM KSM")
    guest = damon.GuestChecks(vms, r["guest_capabilities"], 8192, arm == "A",
                              check_exits=True, expedited=arm == "C")
    samples = list(r["guest_capabilities"])
    for e in r["events"]:
        if e["kind"] not in ("RETAIN", "RELEASE"):
            guest.visit(e)
        samples.extend(e[k] for k in ("guest_capabilities", "exit_guest_capabilities") if k in e)
    check(guest.checked == {v["sandbox_id"] for v in vms}, "private guest readback")
    flush, = prep["flush_audits"]
    check(flush["boot_id"] == (cell.parent / "baseline.host").read_text().splitlines()[2]
          and flush["vmm_cache"] == effective["vmm_cache"], "wrong boot or cache")
    if arm == "A":
        check(effective["vmm_cache"] == "Unsafe" and r["durable_flush"] == "unknown", "upstream storage")
        return cold, {}
    check(flush_audit.observed(flush) and r["durable_flush"] is True, "FLUSH")
    daemon = services["uvm-ublk-daemon"]
    env = services["server"]["env"]
    check(target["guest_expedited"] and target["ram_lower"] == daemon["ram_lower"] == "buffered"
          and daemon["root_io_engine"] == 2 and daemon["ram_io_engine"] == 0
          and "rcupdate.rcu_expedited=1" in prep["spec"]["boot_args"].split()
          and target["host_source"] == env["IDAX_HOST_SOURCE"] == "off"
          and target["standard_prefault"] == env["IDAX_STANDARD_PREFAULT"] == "ahead"
          and env["IDAX_CAPTURE_HANDOFF"] == env["IDAX_RAM_STREAM_HASH"] == "on"
          and all(e["dax"]["capture"]["handoff_enabled"] and "prior_upper_versions" in e
                  for e in r["events"] if e["kind"] == "SNAPSHOT")
          and target["restore_order"] == "longest", "C configuration")
    for sample in samples:
        damon.check_rcu(sample, True)
    flags = list(audit.readbacks(r))
    check(flags and all(t["demand_batch"] == "Y" for t in flags), "demand batching")
    ram_verify.validate_audit(r, read(folder / "ram-verified.json"))
    source_policy(cell / "prep")
    return cold, source_policy(folder, vms)


def paths(folder, graph, r):
    """Match concurrent work by path, then partition barrier events by time."""
    events = r["events"]
    metrics.verify_events(graph, r)
    vms = {v["sandbox_id"]: v for v in r["evidence"]["vms"]}
    ram.audit_ram(events, vms, waves=True)
    dax_evidence.validate_dax(events, r["backend"], fair=True)
    if graph["task"] == "xarray" and graph.get("origin") not in ("epcc-tools", "codex-cli", "epcc-flash"):
        xarray.audit(graph)
        graph = xarray.expand(graph)
    raw = rows(folder / "feedback.jsonl")
    feedback = {v["event"]: v for v in raw}
    check(len(raw) == len(feedback), "duplicate feedback")
    by_path = defaultdict(list)
    for e in events:
        check(0 <= e["start_ns"] <= e["end_ns"] <= r["elapsed_ns"], "invalid event range")
        if e["kind"] not in ("RETAIN", "RELEASE"):
            by_path[e["branch_id"]].append(e)
    wave_paths = [[p["id"] for p in w["paths"]] for w in graph["waves"]]
    bounds = [min(by_path[b][0]["start_ns"] for b in names) for names in wave_paths] + [r["elapsed_ns"]]
    check(len(vms) == len(by_path) == len(r["evidence"]["vms"])
          and len({e["event_id"] for seq in by_path.values() for e in seq}) == sum(map(len, by_path.values()))
          and {seq[0]["sandbox_id"] for seq in by_path.values()} == set(vms), "VM coverage")
    held, saved, retired, observations = {}, {}, {}, {}
    waves, peak, barriers = [], 0, 0
    for n, (wave, begin, end) in enumerate(zip(graph["waves"], bounds, bounds[1:]), 1):
        live = set(held)
        entries, saves, exits = [], [], []
        for p in wave["paths"]:
            branch, parent = p["id"], p["parent"]
            seq = by_path.pop(branch)
            first, last = seq[0], seq[-1]
            entries.append(first)
            exits.append(last)
            expected = ["FORK" if parent else "START", *(op["kind"] for op in p["ops"])]
            if p["save"]:
                expected.append("SNAPSHOT")
            check([e["kind"] for e in seq] == expected + ["RETIRE"], "unexpected path " + branch)
            sid = first["sandbox_id"]
            cursor = begin
            for event in seq:
                check(cursor <= event["start_ns"] and event["end_ns"] <= end
                      and event["end_ns"] - event["start_ns"] == event["elapsed_ns"]
                      and event["sandbox_id"] == sid, "path timing or identity")
                cursor = event["end_ns"]
            if parent:
                check(parent in live and retired[parent] <= first["start_ns"]
                      and first["parent_branch_id"] == first["checkpoint_id"] == parent
                      and first["snapshot_id"] == held[parent], "wrong or live parent")
            retired[branch] = last["end_ns"]
            if p["save"]:
                save = seq[-2]
                check(save["checkpoint_id"] == branch and save["snapshot_id"] not in saved.values()
                      and last["end_ns"] <= save["post_exit_at_ns"] <= end, "save identity or barrier")
                held[branch] = saved[branch] = save["snapshot_id"]
                saves.append(save)
            need_first = bool(parent)
            for index, (op, e) in enumerate(zip(p["ops"], seq[1:])):
                check(index == e["index"], "action index")
                if op["kind"] == "WAIT":
                    continue
                f = feedback.pop(e["event_id"])
                observed = observable(f["actual"], command=op["command"],
                                      verbatim=graph["strategy"].startswith("rollout-"))
                if "replay_expected" in op and graph["strategy"].startswith("rollout-"):
                    from evaluation.workloads.tasks.rollout.replay import replay_feedback
                    observed = replay_feedback(graph["task"], observed)
                check(f["command"] == op["command"] and f["branch"] == branch
                      and not f["actual"].get("timed_out") and f["actual"]["exit_code"] == e["exit_code"]
                      and identity(observed) == e["feedback_id"],
                      "feedback identity")
                check(e["before"]["diskseq"] == e["after"]["diskseq"] == vms[sid]["diskseq"]
                      and min(metrics.blocks(e, k) for k in ("read", "write")) >= 0, "root I/O identity")
                if need_first and e["kind"] == "TOOL":
                    check(e["start_ns"] <= first["start_ns"] + e["restore_to_first_ns"] <= e["end_ns"],
                          "incorrect first tool boundary")
                    need_first = False
                else:
                    check("restore_to_first_ns" not in e, "extra first tool")
                if e["kind"] in ("SCORE", "VERIFY"):
                    passed = e["exit_code"] == 0
                    if graph.get("strategy", "").startswith("rollout-"):
                        from evaluation.workloads.rollout import verdict
                        passed = verdict(f["actual"])["passed"]
                    check(e["passed"] == int(passed), "pass count")
                observations[n, branch, index] = (e, op.get("action"))
        start_exit = min(e["start_ns"] for e in exits)
        stop_exit = max(e["end_ns"] for e in exits)
        start_save = min((e["start_ns"] for e in saves), default=start_exit)
        check(begin <= start_save <= start_exit <= stop_exit <= end
              and all(e["end_ns"] <= start_exit for e in saves), "wave boundaries")
        peak = max(peak, len(held))
        tail = [e for e in events if e["kind"] in ("RETAIN", "RELEASE") and begin <= e["start_ns"] < end]
        barriers += len(tail)
        releases = [e for e in tail if e["kind"] == "RELEASE"]
        check(all(stop_exit <= e["start_ns"] <= e["end_ns"] <= end for e in tail)
              and [e["branch_id"] for e in releases] == wave["release"]
              and Counter(e["branch_id"] for e in tail if e["kind"] == "RETAIN")
              == Counter(live.difference(wave["release"])), "release wave")
        for e in releases:
            check(held.pop(e["branch_id"]) == e["snapshot_id"], "wrong snapshot released")
        waves.append(dict(wave=n, begin=begin, end=end, task_ns=start_save-begin,
                          save_ns=start_exit-start_save, exit_ns=stop_exit-start_exit, tail_ns=end-stop_exit,
                          held=len(held), releases=len(releases), entries=entries, saves=saves, exits=exits))
    check(not held and not by_path and not feedback and peak == r["peak_snapshots"]
          and barriers == sum(e["kind"] in ("RETAIN", "RELEASE") for e in events), "incomplete graph")
    check(bounds[0] + sum(w[k] for w in waves for k in ("task_ns", "save_ns", "exit_ns", "tail_ns"))
          == r["elapsed_ns"], "wave accounting")
    return waves, observations


def pair(root, name):
    graph = read_graph(GRAPHS / (name + ".json"))
    check(f'{name} {graph["digest"]} {CAPS[name]} GiB' in (root / "graphs.txt").read_text().splitlines(),
          "unlocked graph")
    check(read(GRAPHS / (graph["task"] + ".input.json")) == graph["input"], "input file changed")
    result = {}
    for arm in ORDER[name]:
        cell = root / (graph["task"] + "-" + arm)
        folder = cell / "replay" / name / arm
        check(all((root / (label + ".rc")).read_text().strip() == "0"
                  for label in (f"{name}-{arm}", cell.name+"-prepare")), "nonzero runner exit")
        r = read(folder / "result.json")
        cold, counters = environment(cell, folder, name, arm, graph, r)
        waves, actions = paths(folder, graph, r)
        result[arm] = dict(r=r, folder=folder, cold=cold, counters=counters, waves=waves, actions=actions)
    a, c = result["A"], result["C"]
    check(a["r"]["storage"] == c["r"]["storage"] and a["actions"].keys() == c["actions"].keys(),
          "different storage or actions")
    for key, (left, action) in a["actions"].items():
        right, other = c["actions"][key]
        check(action == other and left["kind"] == right["kind"] and
              (action in xarray.PROBES or all(left[k] == right[k] for k in ("exit_code", "feedback_id"))),
              "unexpected difference at " + str(key))
    return result


if __name__ == "__main__":
    import sys
    for label in sys.argv[2:] or ORDER:
        for side, data in pair(Path(sys.argv[1]), label).items():
            print(label, side, "PASS", len(data["waves"]), len(data["actions"]), data["r"]["elapsed_ns"])
