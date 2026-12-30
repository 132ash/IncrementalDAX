"""Check effective capture and guest switches. Retire only verified disposable RAM links."""
from pathlib import Path
import re
from evaluation.workloads.runner.backends import BRANCH_VARIANTS, CLEAR_BUILD, SHARED_READ_BUILDS, INDEXED_BUILDS, PUBLISH_BUILDS, get_profile
from evaluation.workloads.runner.events import check
from .policy import COMPACT
from .ram_verify import validate_timing
from .vm.host_source import HANDOFF_MODES


def _server_build(receipt):
    service = receipt.get("evidence", {}).get("services", {}).get("server", {})
    parts = Path(service.get("executable", "")).parts
    if len(parts) >= 5 and parts[-4:] == ("integrated", "cargo", "release", "server"):
        return parts[-5]


def check_policy(receipt, policy, *, extra=None):
    compact = policy == "C-compact"
    backend = BRANCH_VARIANTS["C" if compact else policy]
    expected = get_profile(backend, fair=True)["env"] | (COMPACT if compact else {}) | (extra or {})
    check(receipt["requested"]["env"] == expected, "inconsistent requested environment")
    streaming = _server_build(receipt) in PUBLISH_BUILDS
    for event in receipt["events"]:
        if event["kind"] != "SNAPSHOT" or policy == "A":
            continue
        c = event["dax"]["capture"]
        check(c["handoff_budget_us"] == 0 and c["handoff_compact"] is compact,
              "broker flags differ from policy")
        check(c["base_installed_pages"] + c["incremental_installed_pages"] == c["installed_pages"],
              "invalid install counts")
        service = receipt.get("evidence", {}).get("services", {}).get("server", {})
        switch = service.get("env", {}).get("IDAX_RAM_STREAM_HASH")
        check(switch == ("on" if streaming else None), "unexpected RAM digest mode")
        validate_timing(event, stream=streaming)


def clear_samples(receipt):
    """Recover each actual save once, including a root observed only via children."""
    flags = receipt["switches"]
    enabled = "clear_cache" in flags
    build = _server_build(receipt)
    if build != CLEAR_BUILD:
        check(not enabled, "guest clear switch on unsupported build")
        if build not in SHARED_READ_BUILDS:
            return {}
    if enabled:
        check(receipt["variant"] == "S" and flags == {"clear_cache": "Y"}
              and not receipt["reclaim"], "invalid guest cache clearing arm")
    # The original capability probe runs at cold create, before any switch.
    cold = receipt["guest_capabilities"]
    check(cold and all(sample["native_cache"]["clear_cache"] == "N"
                       and sample["native_cache"]["clear_counts"] == "0" for sample in cold),
          "unexpected cold guest cache policy")
    fields = ("attempted", "cleared", "skipped", "resident", "scan_ns", "confirm_ns")
    lineage, saves, observed = {}, {}, {}
    for event in receipt["events"]:
        branch = event.get("branch_id")
        if event["kind"] == "START":
            lineage[branch] = ()
        elif event["kind"] == "FORK":
            lineage[branch] = lineage[event["parent_branch_id"]]
        elif event["kind"] == "SNAPSHOT" and enabled:
            check(branch not in saves, "repeated guest clear cut")
            saves[branch] = event["dax"]["capture"]["stages"]["report_free_ioctl_ns"]
            lineage[branch] += (branch,)
        for key in ("guest_capabilities", "exit_guest_capabilities"):
            if key not in event:
                continue
            cache = event[key]["native_cache"]
            check(cache["clear_cache"] == ("Y" if enabled else "N"), "wrong clear switch readback")
            lines = cache["clear_counts"].splitlines()
            history = lineage[branch]
            check(len(lines) == len(history) + 1 and lines[0] == str(len(history)),
                  "wrong number of guest clear passes")
            for cut, line in zip(history, lines[1:]):
                nums = line.split()
                check(len(nums) == len(fields) and all(re.fullmatch("[0-9]+", n) for n in nums),
                      "invalid guest clear counters")
                row = dict(zip(fields, map(int, nums)))
                check(row["attempted"] == row["cleared"] + row["skipped"]
                      and row["resident"] <= row["cleared"] and min(row["scan_ns"], row["confirm_ns"]) > 0
                      and row["scan_ns"] + row["confirm_ns"] <= saves[cut],
                      "guest clear accounting mismatch")
                check(observed.setdefault(cut, row) == row, "inherited guest clear counters changed")
    check(saves.keys() == observed.keys(), "missing guest clear history")
    return observed


def readbacks(receipt):
    clear_samples(receipt)
    # The older checkpoint diagnostics have their own sampling and fault
    # injection rules. Keep their checks independent of the replay switches.
    flags = receipt["switches"]
    indexed = _server_build(receipt) in INDEXED_BUILDS
    controls = {"handoff_mode", "discard_handoff"}
    tracked = set(flags) == controls
    if tracked:
        check((flags["handoff_mode"], flags["discard_handoff"]) in HANDOFF_MODES.values(),
              "unknown handoff experiment")
        if indexed or flags["handoff_mode"] != "2":
            check(indexed and receipt["variant"] == "C", "handoff requires the indexed C build")
    elif indexed:
        check(controls.isdisjoint(flags), "incomplete or mixed indexed handoff controls")
        flags = dict(handoff_mode="0", discard_handoff="N")
        tracked = True
    if tracked:
        from evaluation.checkpoint.pages import discard_counts
        installed = {}
        pending = set()
    for event in receipt["events"]:
        if tracked:
            branch = event["branch_id"]
            if event["kind"] == "START":
                installed[branch] = 0
            elif event["kind"] == "FORK":
                installed[branch] = installed[event["parent_branch_id"]]
                if indexed:
                    pending.add(branch)
            elif event["kind"] == "SNAPSHOT":
                installed[branch] += event["dax"]["capture"]["installed_pages"]
        for key in ("guest_capabilities", "exit_guest_capabilities"):
            cache = event.get(key, {}).get("native_cache")
            if not cache:
                continue
            if tracked:
                check(all(cache[k] == flags[k] for k in ("handoff_mode", "discard_handoff"))
                      and cache["discard_sample"] == "0" and cache["discard_timeout"] == "N"
                      and cache["discard_reuse"] == "N", "unexpected handoff readback")
                if indexed:
                    counts = cache["handoff_counts"].split()
                    check(len(counts) == 19 and counts[0] == flags["handoff_mode"]
                          and all(re.fullmatch("[0-9]+", n) for n in counts), "bad handoff counters")
                    if flags["handoff_mode"] == "3":
                        # Only the indexed path resolves the mapping before checking residency.
                        candidate, resident, resolved, done = map(int, counts[14:18])
                        check(candidate >= resolved >= resident >= done == installed[branch],
                              "inconsistent indexed installation counts")
                    pending.discard(branch)
                stats = discard_counts(cache["discard_counts"])
                expected = installed[branch] if flags["discard_handoff"] == "Y" else 0
                check(stats["installed"] == expected and stats["eligible"] == stats["sent"]
                      == stats["acked"] + stats["failed"] and stats["sent"] + stats["busy"] <= expected
                      and not stats["held"] and not stats["bad_sentinel"], "inconsistent old-page accounting")
            for switch, default in (("dirty_gaps", "N"), ("full_overwrite", "Y")):
                check(cache[switch] == receipt["switches"].get(switch, default),
                      "guest readback differs for " + switch)
            if "demand_batch" in cache or "demand_batch" in receipt["switches"]:
                check(cache.get("demand_batch") == receipt["switches"].get("demand_batch", "Y"),
                      "guest readback differs for demand_batch")
            counts = [int(v) for v in cache["gap_counts"].split()]
            check(len(counts) == 4 and min(counts) >= 0, "invalid guest gap counts")
            yield dict(branch=event["branch_id"], event=event["kind"],
                       dirty_gaps=cache["dirty_gaps"], full_overwrite=cache["full_overwrite"],
                       demand_batch=cache.get("demand_batch"),
                       **dict(zip(("maps", "fallbacks", "activations", "gap_pages"), counts)))
    if tracked and indexed:
        check(not pending, "missing restored guest handoff counters")


def retire(root, result):
    """Remove only disposable, digest-named managed links in this finished run.

    The repository outlives the service. Never touch prepared caches, unverified
    attempts, other runs, source files or logs.
    """
    if result["status"] != "PASS" or not result["service_cleanup"]["verified"]:
        return
    run = Path(result["runtime"])
    backend = result["backend"]
    check(re.fullmatch(r"agentenv-upstream|idax-[a-z-]+", backend)
          and run.parent == root.resolve() / "runtime" / backend
          and re.fullmatch("[0-9a-f]{16}", run.name), "unowned runtime")
    directory = run / "service/snapshot-store/repository/managed-layers"
    check(directory.resolve() == directory, "unexpected redirect")
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        if (re.fullmatch(r"sha256_[0-9a-f]{64}\.overlaybd\.commit", path.name)
                and not path.is_symlink() and path.is_file()):
            path.unlink()


def check_version(receipt, mode, trace, root):
    """Check effective state on both sides of the device after cold boot and restore."""
    from .backends import version_options
    env = version_options(mode, trace=trace, root=root)
    check_policy(receipt, "C", extra=env)
    active = mode != "off"
    samples = list(receipt["guest_capabilities"])
    for event in receipt["events"]:
        for key in ("guest_capabilities", "exit_guest_capabilities"):
            if key in event:
                samples.append(event[key])
        if event["kind"] not in ("SNAPSHOT", "FORK"):
            continue
        dev = event["dax"]["discard"]
        check(dev["offered"] is active and dev["acked"] is active and not dev["failed"]
              and dev["completed"] <= dev["requests"], "virtio-blk DISCARD negotiation or error")
        if event["kind"] != "SNAPSHOT":
            continue
        capture = event["dax"]["capture"]
        io = capture["native_io"]
        check(not io["discard_errors"] and io["discard_trace"] is trace
              and not io.get("trace_errors") and io["discard_bytes"] % 512 == 0
              and dev["sectors"] * 512 >= io["discard_bytes"]
              and (active or io["discards"] == dev["requests"] == 0), "native DISCARD mismatch")
        policy = capture["block_index"]["compact_policy"]
        check(policy["trace"] is trace and policy["reuse"] is (mode == "reuse")
              and policy["defer"] is (mode == "defer"), "compaction policy mismatch")
        check(bool(event.get("mutation_trace")) is trace, "wrong trace state")
    check(samples, "missing cold guest")
    for sample in samples:
        disk = sample["version_disk"]
        check(disk["limit"] == (262144 if active else 0) and disk["mounts"]
              and all(("discard" in m.split(",")) == active for m in disk["mounts"])
              and disk["dirty"] == dict(dirty_background_bytes=0, dirty_background_ratio=10,
                  dirty_ratio=20, dirty_bytes=0, dirty_writeback_centisecs=500, dirty_expire_centisecs=3000),
              "guest release or writeback policy mismatch")
        params = sample["native_cache"]
        check(params["discard_handoff"] == "N" and params["handoff_mode"] == "0"
              and params["full_overwrite"] == "Y", "unexpected guest handoff")
    if not trace:
        check(receipt["version_usage"] and not receipt["version_usage"][-1]["after"]["held"],
              "missing final publication barrier")
        for event in receipt["events"]:
            if event["kind"] != "RETIRE":
                continue
            io = event["version_io"]
            vmm = io["vmm"]
            check(io["limit"] >= 262144 and not vmm["failed"] and vmm["acked"] is active
                  and vmm["offered"] is active and vmm["completed"] <= vmm["requests"]
                  and io["sectors"] >= vmm["sectors"] and (active or not io["sectors"]),
                  "inconsistent VMM and native discard counters at exit")
