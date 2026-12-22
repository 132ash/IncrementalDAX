"""Check effective capture and guest switches. Retire only verified disposable RAM links."""
from pathlib import Path
import re
from evaluation.workloads.runner.backends import BRANCH_VARIANTS, PUBLISH_BUILDS, get_profile
from evaluation.workloads.runner.events import check
from .policy import COMPACT
from .ram_verify import validate_timing


def check_policy(receipt, policy, *, extra=None):
    compact = policy == "C-compact"
    backend = BRANCH_VARIANTS["C" if compact else policy]
    expected = get_profile(backend, fair=True)["env"] | (COMPACT if compact else {}) | (extra or {})
    check(receipt["requested"]["env"] == expected, "inconsistent requested environment")
    for event in receipt["events"]:
        if event["kind"] != "SNAPSHOT" or policy == "A":
            continue
        c = event["dax"]["capture"]
        check(c["handoff_budget_us"] == 0 and c["handoff_compact"] is compact,
              "broker flags differ from policy")
        check(c["base_installed_pages"] + c["incremental_installed_pages"] == c["installed_pages"],
              "invalid install counts")
        service = receipt.get("evidence", {}).get("services", {}).get("server", {})
        server = Path(service.get("executable", ""))
        streaming = any(server.parts[-5:] == (build, "integrated", "cargo", "release", "server")
                        for build in PUBLISH_BUILDS)
        switch = service.get("env", {}).get("IDAX_RAM_STREAM_HASH")
        check(switch == ("on" if streaming else None), "unexpected RAM digest mode")
        validate_timing(event, stream=streaming)


def readbacks(receipt):
    for event in receipt["events"]:
        for key in ("guest_capabilities", "exit_guest_capabilities"):
            cache = event.get(key, {}).get("native_cache")
            if not cache:
                continue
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
