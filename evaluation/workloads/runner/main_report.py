"""Offline resource and event measurements for prepared, zero-wait EPCC replays."""
import argparse
from collections import Counter
import csv
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean

from evaluation.workloads.common.sampling.agent_provider import BRANCH_MODEL, DEFAULT_MODEL
from evaluation.workloads.inputs import LEGACY_GUEST, ROLLOUT_GUEST, guest_size, workload
from . import audit, ram_verify
from .backends import BRANCH_VARIANTS, CLEAR_BUILD, READAHEAD_BUILD, READAROUND_BUILD, SHARED_READ_BUILDS, STREAM_BUILD
from .events import check
from .metrics import G, dump, percentile, verify_events
from .policy import AGENT_CAPS, AGENT_DIR, BRANCH_CAPS, BRANCH_DIR, BRANCH_GPT_DIR, BRANCH_WIDTHS
from .run import FORK_SCOPES, check_inputs
from .runtime import load_asb_runtime
from .vm import damon, flush_audit, host_source
from .waves import memory_bins, memory_window


def memory(r, samples):
    """All rates use the same clipped window. File counters include file-backed RAM."""
    out = memory_window(r, samples)
    origin, elapsed = r["rollout_start_monotonic_ns"], r["elapsed_ns"]
    stats = [s["memory_stat"] for s in samples]
    out.update(first_sample_ms=(samples[0]["monotonic_ns"] - origin) / 1e6,
               last_sample_ms=(samples[-1]["monotonic_ns"] - origin) / 1e6)
    counters = {}
    for name in ("file", "shmem"):
        values = [s.get(name) for s in stats]
        if all(type(v) is int and v >= 0 for v in values):
            counters[name] = values
    if len(counters) == 2:
        cache = [f - s for f, s in zip(counters["file"], counters["shmem"])]
        if min(cache) >= 0:
            counters["page_cache"] = cache
    out["page_cache_available"] = int("page_cache" in counters)
    for name in ("file", "shmem", "page_cache"):
        peak = area = avg = None
        if name in counters:
            series = [dict(s, memory_current=v) for s, v in zip(samples, counters[name])]
            _, window, _ = memory_bins(series, origin, [0, elapsed])
            peak, area = window["peak_B"] / G, window["gib_s"]
            avg = area / (elapsed / 1e9)
        out.update({name + "_sampled_peak_gib": peak, name + "_gib_s": area, name + "_avg_gib": avg})
    return out


def distribution(prefix, ns):
    values = [v / 1e6 for v in ns]
    check(values and min(values) > 0, "missing or nonpositive " + prefix)
    stats = dict(count=len(values), sum_ms=sum(values), mean_ms=mean(values),
                 p50_ms=percentile(values, .50), p95_ms=percentile(values, .95))
    return {prefix + "_" + k: v for k, v in stats.items()}


def event_metrics(r, graph):
    verify_events(graph, r)
    paths = {p["id"]: (n, p) for n, w in enumerate(graph["waves"], 1) for p in w["paths"]}
    parents = {b for b, (_, p) in paths.items() if p["save"]}
    details, series = [], {}
    names = {"START": "start", "TOOL": "tool", "SNAPSHOT": "checkpoint", "FORK": "restore"}
    expected = Counter((b, "FORK" if p["parent"] else "START") for b, (_, p) in paths.items())
    expected.update((b, "SNAPSHOT") for b in parents)
    expected.update((b, "RETIRE") for b in paths)
    expected.update((b, "TOOL") for b, (_, p) in paths.items() for op in p["ops"] if op["kind"] == "TOOL")
    forked, feedback = {}, set()
    for e in r["events"]:
        kind = e["kind"]
        if kind not in names and kind != "RETIRE":
            continue
        b, ns = e["branch_id"], e["elapsed_ns"]
        check(expected[b, kind] > 0 and 0 <= e["start_ns"] < e["end_ns"] <= r["elapsed_ns"]
              and e["end_ns"] - e["start_ns"] == ns, "unexpected branch or invalid timing")
        expected[b, kind] -= 1
        wave, path = paths[b]
        row = dict(wave=wave, branch=b, kind=kind, start_ms=e["start_ns"] / 1e6, elapsed_ms=ns / 1e6)
        if kind in names:
            series.setdefault(names[kind], []).append(ns)
        if kind == "FORK":
            check(e["parent_branch_id"] == path["parent"], "changed restore parent")
            forked[b] = e
        if kind == "TOOL":
            # The older EPCC graphs name their release paths cut*. A branch
            # graph may have multiple roots and repeated tools per VM.
            if graph.get("strategy") in BRANCH_WIDTHS or graph.get("origin") == "codex-session" or graph.get("strategy", "").startswith("rollout-"):
                part = "restored_tool" if path["parent"] else "root_tool"
            else:
                part = "prefix" if b.startswith("cut") else "child"
            row["part"] = part
            series.setdefault(part, []).append(ns)
            if path["parent"] and b not in feedback:
                check("restore_to_first_ns" in e, "missing first feedback")
                first = e["restore_to_first_ns"]
                check(b in forked and forked[b]["end_ns"] <= e["start_ns"]
                      <= forked[b]["start_ns"] + first <= e["end_ns"],
                      "misaligned first feedback")
                feedback.add(b)
                series.setdefault("first", []).append(first)
                row["restore_to_first_ms"] = first / 1e6
            else:
                check("restore_to_first_ns" not in e, "extra first feedback")
        if kind == "SNAPSHOT" or (kind == "RETIRE" and b in parents):
            key = "create" if kind == "SNAPSHOT" else "exit"
            duration = e[key + "_ns"]
            check(0 < duration <= ns, "nested duration outside event")
            series.setdefault(key, []).append(duration)
            row[key + "_ms"] = duration / 1e6
        details.append(row)
    need_first = forked.keys()
    if graph.get("strategy", "").startswith("rollout-"):
        need_first = {b for b in forked if any(o["kind"] == "TOOL" for o in paths[b][1]["ops"])}
    check(not any(expected.values()) and feedback == need_first, "incomplete replay")
    fields = {k: v for name, durations in series.items() for k, v in distribution(name, durations).items()}
    return fields, details


def _guest_size(graph, target):
    # Only old single-fork receipts predate the explicit replay size.
    if graph.get("scope") in FORK_SCOPES and not {"replay_guest_mib", "replay_vcpus"} & target.keys():
        check(guest_size(graph["input"]["spec"]) == LEGACY_GUEST, "expected explicit 1x4096 fork guest")
        return LEGACY_GUEST
    check((target.get("replay_vcpus"), target.get("replay_guest_mib")) == ROLLOUT_GUEST,
          "expected 1x4096 replay")
    return ROLLOUT_GUEST


def verify_environment(folder, graph, target, r):
    """Recheck the runtime evidence and the post-PASS proofs kept after VM retirement."""
    load_asb_runtime()
    from zero_residency import audit_zero_residency
    audit_zero_residency(folder, r)
    cpu, mib = _guest_size(graph, target)
    expected = workload(graph["task"], vcpu=cpu, memory_mib=mib)
    spec = json.loads((folder / "prepared-cache.json").read_bytes())["spec"]
    check(json.loads((folder / "request.json").read_bytes())["workload"] == expected
          and r["input_digest"] == expected["input_digest"] and r["image"] == expected["spec"]["image"]
          and spec["images"] == [r["image"]["reference"]] and spec["backend"] == r["backend"]
          and spec["build_id"] == r["build_id"] and spec["guest_kernel_sha256"] == r["guest_kernel_sha256"]
          and not target["drop_host_caches"], "input or preparation mismatch")
    arm = folder.name
    audit.check_policy(r, arm)
    effective = r["effective"]
    vms = r["evidence"]["vms"]
    ksm = r["vmm_ksm_states"]
    check(all(effective[k] is True for k in ("free_page_reporting", "damon", "body_direct_io", "upper_direct_io",
                                             "lower_direct_io", "vmm_direct"))
          and not effective["ksm"] and not effective["allow_internet_access"]
          and len(vms) == sum(len(w["paths"]) for w in graph["waves"])
          and all(v["vcpu"] == cpu and v["memory_mib"] == mib for v in vms)
          and {(v["pid"], v["sandbox_id"]) for v in vms} == {(v["pid"], v["sandbox_id"]) for v in ksm}
          and all(v["ksm_mergeable"] == v["ksm_merge_any"] == "no" and not int(v["ksm_merging_pages"])
                  for v in ksm), "unexpected VM settings")
    guest = damon.GuestChecks(vms, r["guest_capabilities"], mib, arm == "A",
                              check_exits=True, expedited=arm != "A", vcpu=cpu)
    for event in r["events"]:
        if event["kind"] not in ("RETAIN", "RELEASE"):
            guest.visit(event)
    check(guest.checked == {v["sandbox_id"] for v in vms}, "unchecked VM")
    services = r["evidence"]["services"]
    install = Path(services["server"]["executable"]).parents[2].parts[-2:]
    if arm == "A":
        check(install == ("fair", "upstream") and effective["vmm_cache"] == "Unsafe"
              and r["durable_flush"] == "unknown", "upstream installation or storage policy")
        return "upstream"
    build = target["optimization_build"]
    env = services["server"]["env"]
    flush, = r["evidence"]["flush_audits"]
    check(build in (STREAM_BUILD, READAHEAD_BUILD, READAROUND_BUILD, CLEAR_BUILD, *SHARED_READ_BUILDS)
          and install == (build, "integrated")
          and target["guest_expedited"] and target["host_source"] == env["IDAX_HOST_SOURCE"] == "off"
          and target["ram_lower"] == services["uvm-ublk-daemon"]["ram_lower"] == "buffered"
          and target["standard_prefault"] == env["IDAX_STANDARD_PREFAULT"] == "ahead"
          and env["IDAX_INCREMENTAL_DAX"] == ("on" if arm in ("M", "C") else "off")
          and env["IDAX_CAPTURE_HANDOFF"] == ("on" if arm == "C" else "off")
          and flush["build_id"] == r["build_id"] and flush["backend"] == r["backend"]
          and flush["vmm_cache"] == effective["vmm_cache"] and flush_audit.observed(flush)
          and r["durable_flush"] is True, "unexpected integrated runtime")
    # A pruned generation-zero PaTR root also supplies a terminal guest sample.
    kinds = ("FORK", "VERIFY") if graph["strategy"] == "branch-patr" or graph["strategy"].startswith("rollout-") else ("FORK",)
    check({x["branch"] for x in audit.readbacks(r)} ==
          {e["branch_id"] for e in r["events"] if e["kind"] in kinds}, "guest readback coverage")
    if graph["strategy"].startswith("rollout-") and not any(p["save"] for w in graph["waves"] for p in w["paths"]):
        check(not any(e["kind"] in ("SNAPSHOT", "FORK") for e in r["events"]), "unplanned checkpoint")
    else:
        ram_verify.validate_audit(r, json.loads((folder / "ram-verified.json").read_bytes()))
    with (folder / "host-source.jsonl").open() as stream:
        records = [json.loads(line) for line in stream]
    expected = {v["pid"]: v["cold"] for v in vms}
    check(Counter((v["pid"], v["stage"]) for v in records) ==
          Counter((pid, stage) for pid in expected for stage in ("ready", "exit")), "missing VMM samples")
    for sample in records:
        check(sample["cold"] == expected[sample["pid"]] and sample["mode"] == "off"
              and sample["standard_prefault"] == "ahead" and sample["restore_order"] == "longest",
              "wrong VMM policy")
        host_source.validate("off", sample["cold"], sample)
        host_source.handoff_reads(sample, sample["cold"], sample["stage"])
        host_source.check_base_policy(build, sample["stats"])
    return build


def cleanup_verified(r):
    cleanup = r.get("service_cleanup") or {}
    return (cleanup.get("verified") is True and cleanup.get("credentials_removed") is True
            and not any(v for k, v in cleanup.items() if k not in ("verified", "credentials_removed")))


def measure(folder, graph, target, raw, *, clear=False):
    arm = folder.name
    r = json.loads(raw)
    if clear:
        check(arm == "S" and target["optimization_build"] == CLEAR_BUILD, "wrong guest clear build or arm")
    switches = {"clear_cache": "Y"} if clear else {}
    if arm == "C":
        switches = {"handoff_mode": "3", "discard_handoff": "Y"}
    check(r["status"] == "PASS" and cleanup_verified(r) and r["rollout_started"]
          and r["graph_id"] == graph["digest"] and r["batch"] == folder.parents[2].name
          and (arm in ("A", "S", "C") or (arm == "M" and graph["strategy"] == "offline-smoke"))
          and arm == r["variant"] and r["backend"] == BRANCH_VARIANTS[arm]
          and r["wait"] == "zero" and r["fair"] and not r["reclaim"]
          and r["guest_cache_policy"] == "natural" and r["host_cache_policy"] == "zero-residency-v1"
          and r["require_prepared"] and r["prepared_cache_verified"] and r["image_cache_reused"]
          and r["pre_run_backing_resident_bytes"] == 0 and r["memory_mib"] == _guest_size(graph, target)[1]
          and int(r["memory_limits"]["memory.max"]) == 12 * G and int(r["memory_limits"]["memory.swap.max"]) == 0
          and r["switches"] == switches,
          "expected a verified prepared zero-wait replay")
    check(r["monitor_profile"] == "light" and r["interval_seconds"] == .1
          and not r.get("source_trace") and not r["observer_elapsed_ns"]
          and not any((folder / name).exists() for name in
                      ("diagnose.json", "disk.json", "fork-timeline.jsonl", "refill.json", "observations.json"))
          and all(not {"release_cache", "release_restored", "refill_sha256", "observations_sha256"} & e.keys() for e in r["events"]),
          "instrumented replay")
    installation = verify_environment(folder, graph, target, r)
    with (folder / "monitor/host-timeseries.jsonl").open() as stream:
        samples = [json.loads(line) for line in stream]
    events, details = event_metrics(r, graph)
    limits = {k: max(r[name][k] for name in ("memory_events", "cg_events")) for k in ("max", "oom", "oom_kill")}
    key = dict(graph=folder.parent.name, arm="I" if arm == "C" else arm, result_sha256=sha256(raw).hexdigest())
    row = dict(key, digest=r["graph_id"], build=r["build_id"], installation=installation,
               seconds=r["elapsed_ns"] / 1e9,
               cap_hits=limits["max"], oom=limits["oom"], oom_kill=limits["oom_kill"],
               **memory(r, samples), **events)
    return row, [dict(key, **event) for event in details]


def _branch_inventory(label, graph_id):
    """Select by receipt identity, then verify the full catalog before reporting."""
    for directory, model in ((BRANCH_DIR, BRANCH_MODEL), (BRANCH_GPT_DIR, DEFAULT_MODEL)):
        manifest = directory / "digests.csv"
        if manifest.is_file():
            with manifest.open() as stream:
                if any(row["task"] + "-" + row["strategy"] == label and row["digest"] == graph_id
                       for row in csv.DictReader(stream)):
                    return check_inputs(directory, BRANCH_CAPS, model=model)
    raise ValueError("unknown branch graph digest for " + label)


def report(output, batches):
    inventory = {}
    runs, events, failures, seen = [], [], [], set()
    for number, batch in enumerate(batches, 1):
        target = json.loads((batch / "target.json").read_bytes())
        folders = sorted((batch / "replay").glob("*/*"))
        check(folders, "empty replay batch")
        for folder in folders:
            label = folder.parent.name
            check(label in BRANCH_CAPS or label in AGENT_CAPS, "unknown EPCC graph")
            raw = (folder / "result.json").read_bytes()
            digest = sha256(raw).hexdigest()
            check(digest not in seen, "duplicate replay")
            seen.add(digest)
            receipt = json.loads(raw)
            if label in BRANCH_CAPS:
                # A failed startup may precede graph execution. Such a failure
                # cannot select the model for subsequent runs.
                graph_id = receipt.get("graph_id")
                if graph_id is not None or receipt["status"] != "FAIL":
                    if label not in inventory:
                        inventory.update(_branch_inventory(label, graph_id))
                    check(graph_id == inventory[label]["digest"],
                          "mixed or unknown branch graph digest for " + label)
            elif label not in inventory:
                inventory.update(check_inputs(AGENT_DIR, AGENT_CAPS))
            if receipt["status"] == "FAIL":
                # Do not emit arbitrary error text, private host names or VM identities.
                arm = folder.name
                check(arm in ("A", "S", "C") and arm == receipt["variant"] and
                      receipt["backend"] == BRANCH_VARIANTS[arm], "unmatched failed replay")
                failures.append(dict(batch=number, graph=label, arm="I" if arm == "C" else arm,
                                     result_sha256=digest, status="FAIL",
                                     cleanup_verified=cleanup_verified(receipt)))
                continue
            row, details = measure(folder, inventory[label], target, raw)
            runs.append(dict(batch=number, **row))
            events.extend(dict(batch=number, **e) for e in details)
    output.mkdir(mode=0o700)
    dump(output / "runs.csv", runs)
    dump(output / "events.csv", events)
    dump(output / "failures.csv", failures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("batch", nargs="+", type=Path)
    args = parser.parse_args()
    report(args.output, args.batch)
