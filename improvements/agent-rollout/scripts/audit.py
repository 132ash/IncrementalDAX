"""Offline validation of the single ordered, zero-wait rollout series."""
from evaluation.workloads.runner.evidence import BUILDS, read, rows, digest, clean, paths
from collections import Counter
from pathlib import Path

from evaluation.workloads.tasks.xarray import legacy as xarray
from evaluation.workloads.runner import audit, metrics, ram_verify
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.workloads.runner.vm import damon, flush_audit, host_source

ORDER = {"xarray-bpo": "AC", "django-patr": "CA", "django-tvcache": "AC",
         "ruff-bpo": "CA", "ruff-patr-long": "AC"}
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
