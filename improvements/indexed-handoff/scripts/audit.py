"""Audit retained indexed handoff replays offline. Only uninstrumented runs contribute costs."""
import argparse
from collections import defaultdict
from importlib import import_module
from pathlib import Path
from statistics import mean

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.checkpoint.pages import discard_counts
from evaluation.checkpoint.report import counter_delta
from evaluation.checkpoint.timeline import JOURNAL
from evaluation.workloads.inputs import workload
from evaluation.workloads.runner import audit, metrics, ram_verify
from evaluation.workloads.runner.backends import BRANCH_VARIANTS, INDEXED_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.runtime import load_asb_runtime
from evaluation.workloads.runner.vm import damon, flush_audit
from evaluation.workloads.runner.vm.host_source import HANDOFF_MODES

rollout = import_module("improvements.agent-rollout.scripts.audit")
reuse = import_module("improvements.cache-reuse.scripts.audit")
read = rollout.read
RELEASE_ID = "32165cc091cf4166072d0e73eed1d18f0ba599d1f32b39bc5f5c1ff77061e64b"
ARMS = {HANDOFF_MODES[k]: v for k, v in (
    ("resident-discard", "R"), ("journal", "W"), ("discard", "T"),
    ("indexed-only", "J"), ("indexed", "I"))}
DISCARD_DELTAS = ("installed", "acked", "busy", "alloc_failed", "failed", "timeouts",
                  "ranges", "calls", "tlb_ns", "wait_ns", "host_ns")
TRANSFER = ("ranges_calls", "range_rows", "ranges_rx_bytes", "handoff_tx_bytes",
            "ranges_vsock_ns", "guest_handoff_ns", "prepare_source_rpc_ns")


def arm_name(variant, flags):
    check(variant in ("S", "M", "C"), "unexpected backend")
    if flags == {}:
        return variant
    check(variant == "C" and set(flags) == {"handoff_mode", "discard_handoff"}, "unexpected switches")
    pair = flags["handoff_mode"], flags["discard_handoff"]
    check(pair in ARMS, "unknown handoff policy")
    return ARMS[pair]


def graph_for(base, label):
    if label == reuse.RELEASE:
        graph = read_graph(base / "frozen" / (label + ".json"))
        check(graph["digest"] == RELEASE_ID, "different release capture")
        return graph
    check(label in CAPS and label.startswith(("c4-", "ruff-")), "unknown graph")
    return read_graph(GRAPHS / (label + ".json"))


def validate(folder, r, graph, manifest, *, profile=None):
    reuse.clean(r)
    cpu, mib, cap = profile or ((1, 4096, 12) if graph["task"] == "c4" else (2, 8192, 30.5))
    work = workload(graph["task"], vcpu=cpu, memory_mib=mib)
    target = read(folder.parents[2] / "target.json")
    check(r["batch"] == folder.parents[2].name and r["graph_id"] == graph["digest"]
          and r["input_digest"] == work["input_digest"]
          and read(folder / "request.json")["workload"] == work and r["image"] == work["spec"]["image"]
          and (target.get("replay_vcpus", 2), target.get("replay_guest_mib", 8192)) == (cpu, mib)
          and r["memory_limits"] == {"memory.max": str(int(cap * metrics.G)), "memory.swap.max": "0"}
          and r["variant"] == folder.name and r["backend"] == BRANCH_VARIANTS[folder.name]
          and r["wait"] == "zero" and r["rollout_started"] and r["fair"] and not r["reclaim"]
          and r["monitor_profile"] == "light" and r["interval_seconds"] == .1
          and r["guest_cache_policy"] == "natural" and not r.get("source_trace")
          and not r["observer_elapsed_ns"] and not (folder / "fork-timeline.jsonl").exists()
          and all(not r[field][k] for field in ("memory_events", "cg_events") for k in ("oom", "oom_kill")),
          "wrong input, configuration or OOM")
    installed = read(folder / "prepared-cache.json")
    spec = installed["spec"]
    services, vms = r["evidence"]["services"], r["evidence"]["vms"]
    install = Path(services["server"]["executable"]).parents[2]
    artifacts = manifest["artifacts"]
    build = manifest["standard_kvm"]["build"]
    check(r["build_id"] == manifest["build_id"] == spec["build_id"]
          and r["guest_kernel_sha256"] == artifacts["kernel"]["sha256"] == spec["guest_kernel_sha256"]
          and install.parts[-2:] == (build, "integrated") and target["optimization_build"] == build
          and all(Path(s["executable"]) == install / artifacts[k]["path"] for k, s in services.items())
          and all(Path(v[k]) == install / artifacts[k]["path"] for k in ("kernel", "tools") for v in vms)
          and spec["binaries"] == {str(install / a["path"]): {k: a[k] for k in
              ("device", "inode", "size", "mtime_ns")} for a in artifacts.values()}, "build drift")
    daemon, env = services["uvm-ublk-daemon"], services["server"]["env"]
    check(target["guest_expedited"] and target["ram_lower"] == daemon["ram_lower"] == "buffered"
          and daemon["root_io_engine"] == 2 and daemon["ram_io_engine"] == 0
          and target["host_source"] == env["IDAX_HOST_SOURCE"] == "off"
          and target["standard_prefault"] == env["IDAX_STANDARD_PREFAULT"] == "ahead"
          and target["restore_order"] == "longest" and env["IDAX_RAM_STREAM_HASH"] == env["IDAX_IMAGE_GC"] == "on"
          and r["requested"]["env"].items() <= env.items(), "runtime policy drift")
    effective, ksm = r["effective"], r["vmm_ksm_states"]
    check(all(effective[k] for k in ("free_page_reporting", "damon", "body_direct_io", "upper_direct_io",
                                      "lower_direct_io", "vmm_direct"))
          and not effective["allow_internet_access"] and not effective["ksm"]
          and {(v["pid"], v["sandbox_id"]) for v in vms} == {(v["pid"], v["sandbox_id"]) for v in ksm}
          and all(v["ksm_mergeable"] == v["ksm_merge_any"] == "no" and not int(v["ksm_merging_pages"])
                  for v in ksm), "unexpected VM settings")
    flush, = r["evidence"]["flush_audits"]
    check(not target["drop_host_caches"] and r["require_prepared"] and r["prepared_cache_verified"]
          and r["image_cache_reused"] and installed["image_cache_reused"]
          and spec["images"] == [r["image"]["reference"]] and spec["backend"] == r["backend"]
          and flush["build_id"] == r["build_id"] and flush["backend"] == r["backend"]
          and flush["vmm_cache"] == effective["vmm_cache"] and flush_audit.observed(flush)
          and r["durable_flush"] is True, "cache or FLUSH mismatch")
    load_asb_runtime()
    from zero_residency import audit_zero_residency
    audit_zero_residency(folder, r)
    audit.check_policy(r, folder.name)
    rollout.source_policy(folder, vms)
    # Recompute feedback from raw observations, VM identity, RAM and DAX ancestry,
    # parent exits, and the complete retain/release schedule.
    rollout.paths(folder, graph, r)
    ram_verify.validate_audit(r, read(folder / "ram-verified.json"))
    guest = damon.GuestChecks(vms, r["guest_capabilities"], mib, False, check_exits=True,
                              expedited=True, vcpu=cpu)
    for e in r["events"]:
        if e["kind"] not in ("RETAIN", "RELEASE"):
            guest.visit(e)
    check(guest.checked == {v["sandbox_id"] for v in vms}, "unchecked VM")
    # A pruned generation-zero PaTR root also supplies a terminal guest sample.
    kinds = ("FORK", "VERIFY") if graph["strategy"] == "branch-patr" else ("FORK",)
    check({x["branch"] for x in audit.readbacks(r)} ==
          {e["branch_id"] for e in r["events"] if e["kind"] in kinds}, "guest readback coverage")
    return cpu, mib


def sample(data, mode, discard):
    damon.check_rcu(data, True)
    damon.standard_guest("ahead", data)
    c = data["native_cache"]
    check(c["handoff_mode"] == mode and c["discard_handoff"] == discard and c["count_writes"] == "N"
          and c["discard_sample"] == "0" and c["discard_timeout"] == c["discard_reuse"] == "N",
          "unexpected guest policy")
    actual, *nums = c["handoff_counts"].split()
    journal = dict(zip(JOURNAL, map(int, nums), strict=True))
    journal.update(zip(("pre_freeze_completed", "register_ns", "invalidate_ns"),
                       map(int, c["handoff_cost"].split()), strict=True))
    check(actual == mode and min(journal.values()) >= 0, "invalid handoff counters")
    if mode == "3":
        # indexed_record() has no registration timer. Its zero is not a measurement.
        journal["register_ns"] = None
    disposal = discard_counts(c["discard_counts"])
    counter_delta(disposal, {})
    return journal, disposal


def cut_counters(r):
    mode = r["switches"].get("handoff_mode", "0")
    discard = r["switches"].get("discard_handoff", "N")
    # Cold isolation is sampled before the runner sets the experiment knobs.
    for cold in r["guest_capabilities"]:
        initial, stats = sample(cold, "0", "N")
        check(not any(initial.values()) and not any(stats.values()), "nonempty cold counters")
    roots, parents, totals, observed, first = {}, {}, {None: 0}, {}, {}
    for e in r["events"]:
        b = e["branch_id"]
        if e["kind"] == "START":
            roots[b] = None
        elif e["kind"] == "FORK":
            roots[b] = e["parent_branch_id"]
        elif e["kind"] == "SNAPSHOT":
            parents[b] = roots[b]
            totals[b] = totals[roots[b]] + e["dax"]["capture"]["installed_pages"]
            roots[b] = b
        for key in ("guest_capabilities", "exit_guest_capabilities"):
            if key not in e:
                continue
            root = roots[b]
            journal, d = sample(e[key], mode, discard)
            # Leaf writes keep changing registration counters. Only the snapshot
            # counters are invariant across siblings restored from the same root.
            j = {k: journal[k] for k in ("candidate", "resolved", "resident", "installed", "errors")}
            check(j["installed"] == (totals[root] if mode != "0" else 0)
                  and d["installed"] == (totals[root] if discard == "Y" else 0), "installation mismatch")
            check(observed.setdefault(root, (j, d)) == (j, d), "inconsistent sibling counters")
            if root is not None and (root not in first or e["end_ns"] < first[root][0]):
                first[root] = e["end_ns"], dict(root=root, branch=b, event=e["kind"], mode=mode, **journal)
    deltas = {root: delta(observed, root, parent, mode) for root, parent in parents.items()}
    return deltas, [first[root][1] for root in parents if root in first]


def delta(observed, root, parent, mode):
    # A START can have just one continuation, which saves again before a
    # probe. Neither side of that unobserved boundary has an attributable delta.
    if root not in observed or (parent is not None and parent not in observed):
        return {}
    j, d = observed[root]
    previous, old = observed[parent] if parent is not None else ({}, {})
    counts = {k: v - previous.get(k, 0) for k, v in j.items()}
    order = ("resolved", "resident") if mode == "3" else ("resident", "resolved")
    check(min(counts.values()) >= 0 and counts["candidate"] >= counts[order[0]]
          >= counts[order[1]] >= counts["installed"], "inconsistent journal delta")
    returned = counter_delta(d, old)
    return {"journal_" + k: v for k, v in counts.items()} | {
        "discard_" + k: returned[k] for k in DISCARD_DELTAS}


def is_proof(sub, label, r):
    diagnostic = any("release_restored" in e or "release_cache" in e for e in r["events"])
    check(diagnostic == sub.startswith("proof"), "wrong release audit scope")
    if diagnostic:
        check(label == reuse.RELEASE and r["variant"] in ("S", "C"), "invalid diagnostic graph")
    return diagnostic


def proof(r, name):
    """The frozen graph fixes output hashes. Validate the full reread and any S-only census."""
    restored = [e["release_restored"] for e in r["events"] if "release_restored" in e]
    sizes = []
    if r["variant"] == "S":
        rows, = (e["release_cache"] for e in r["events"]
                 if e["branch_id"] == "r3m8" and "release_cache" in e)
        sizes = [(None, t["size"], v["size"]) for t, v in zip(rows[::2], rows[1::2], strict=True)]
        check(sum(t for _, t, v in sizes) == 729885789 and sum(v for _, t, v in sizes) == 87575480,
              "wrong release split")
    samples = list(reuse.census(r, name, "proof", sizes))
    count, size, digest = restored[0].split()
    return dict(records=count, bytes=size, payload_sha256=digest, census_files=len(samples))


def cuts(r, counters):
    parents = {e["branch_id"]: e["parent_branch_id"] for e in r["events"] if e["kind"] == "FORK"}
    first = defaultdict(list)
    for e in r["events"]:
        if "restore_to_first_ns" in e:
            first[parents[e["branch_id"]]].append(e)
    saves = [e for e in r["events"] if e["kind"] == "SNAPSHOT"]
    for cut, e in zip(metrics.cuts(r), saves, strict=True):
        b = cut["branch"]
        tools = first[b]
        sources = metrics.sources(e)
        check(len({tuple(s["identity"]) for s in sources}) == len(sources)
              and len({s["digest"] for s in e["ram_layers"]}) == len(e["ram_residency"])
              and not e["post_exit"]["enabled"], "duplicate source or explicit cache advice")
        yield dict(root=b, parent=parents.get(b), depth=len(e["ram_layers"]),
                   save_ms=cut["create_ms"], handoff_ms=cut["handoff_ns"] / 1e6,
                   ranges_ms=cut["ranges_ioctl_ns"] / 1e6, guest_handoff_ms=cut["guest_handoff_ioctl_ns"] / 1e6,
                   ram_mib=cut["ram_bytes"] / metrics.M,
                   ram_chain_resident_mib=sum(x["resident"] for x in e["ram_residency"]) / 256,
                   sealed_chain_resident_mib=cut["source_before_pages"] / 256,
                   visited_inodes=cut["visited_inodes"], candidate_pages=cut["candidate_pages"],
                   installed=cut["installed_pages"], incremental=cut["incremental_installed_pages"],
                   first_tools=len(tools), first_tool_ms=mean(e["elapsed_ns"] for e in tools) / 1e6 if tools else None,
                   first_root_read_mib=sum(metrics.blocks(e, "read") for e in tools) / metrics.M,
                   **{k: cut[k] for k in TRANSFER},
                   **counters[b])


def timing(r, graph, details):
    m = metrics.metrics(r)
    tools = [e for e in r["events"] if e["kind"] == "TOOL"]
    starts = [e for e in r["events"] if e["kind"] == "START"]
    data = {k: m[k] for k in ("cap_gib", "saves", "calls", "live", "passed", "ends", "cap_hits",
                              "seconds", "peak_gib", "gib_s", "ram_mib", "create_ms", "handoff_ms",
                              "read_mib", "write_mib", "first_p50_ms", "first_p95_ms")}
    data["start_s"] = sum(e["elapsed_ns"] for e in starts) / 1e9
    durations = [e["elapsed_ns"] / 1e6 for e in tools]
    data["tool_mean_ms"] = mean(durations)
    data["tool_p50_ms"] = metrics.percentile(durations, .50)
    data["tool_p95_ms"] = metrics.percentile(durations, .95)
    if graph in (reuse.FULL, reuse.RELEASE):
        # Preserve the delivery and prefix boundaries used by the C4 heat study.
        c4 = reuse.timing(r, None, graph, None, 1, 4096, None)
        data.update({k: c4[k] for k in ("prefix_s", "prefix_tool_s", "delivery_ms", "delivery_root_mib")})
    for key in ("visited_inodes", "candidate_pages", "installed", "incremental", "journal_candidate",
                "journal_resident", "journal_resolved", "journal_errors", "ranges_ms", "guest_handoff_ms",
                *TRANSFER, *("discard_" + k for k in DISCARD_DELTAS)):
        data[key] = sum(c[key] for c in details) if all(key in c for c in details) else None
    return data


def tables(base):
    manifest = read(base / "manifest.json")
    flags = manifest["standard_kvm"]
    check(manifest["build_id"] == build_identity(manifest) and flags["build"] == INDEXED_BUILD
          and flags["indexed"] is True and flags["wake"] is True, "expected an indexed build")
    output, seen, order = defaultdict(list), set(), defaultdict(list)
    files = sorted(base.glob("*/replay/*/[SMC]/result.json"))
    check(files, "no replay receipts")
    for file in files:
        folder = file.parent
        sub, label = folder.parents[2].name, folder.parent.name
        r = read(file)
        identity = dict(batch=sub, graph=label, backend=folder.name, result_sha256=rollout.digest(file))
        key = r.get("run_id") or identity["result_sha256"]
        check(key not in seen, "duplicate receipt")
        seen.add(key)
        if r["status"] != "PASS":
            output["failures"].append(dict(**identity, status=r["status"], phase=r.get("failure_phase"),
                                           cleaned=r.get("service_cleanup", {}).get("verified")))
            continue
        graph = graph_for(base, label)
        name = arm_name(folder.name, r["switches"])
        cpu, mib = validate(folder, r, graph, manifest)
        counters, chains = cut_counters(r)
        identity.update(arm=name, vcpu=cpu, guest_mib=mib, graph_digest=r["graph_id"],
                        input_digest=r["input_digest"], build_id=r["build_id"])
        if is_proof(sub, label, r):
            output["proof"].append(identity | proof(r, name))
            continue
        details = list(cuts(r, counters))
        output["cuts"].extend(dict(batch=sub, graph=label, arm=name, **c) for c in details)
        output["chains"].extend(dict(batch=sub, graph=label, arm=name, **c) for c in chains)
        order[sub].append((r["rollout_start_monotonic_ns"], identity | timing(r, label, details)))
    for group in order.values():
        for i, (_, row) in enumerate(sorted(group, key=lambda x: x[0]), 1):
            output["runs"].append(dict(ordinal=i, **row))
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    output = tables(args.batch)
    args.out.mkdir(parents=True, exist_ok=False)
    for name, rows in output.items():
        metrics.dump(args.out / (name + ".csv"), rows)


if __name__ == "__main__":
    main()
