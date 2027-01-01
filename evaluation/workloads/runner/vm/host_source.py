"""Opt-in KVM source experiment. Read counters from each live device, never the snapshot."""
from contextlib import nullcontext
import json
from pathlib import Path

from ..backends import (AHEAD_BUILD, BATCHED_REPORT_BUILD, CLEAR_BUILD, COLD_BUILD, COLD_MODES, COMBINED_BUILDS, DEMAND, DERIVATIVES, FAST_BUILD, FAST_MODES, HOST_BUILD, IDAX, INDEXED_BUILDS, RESTORE_BUILD, STATIC,
                        RAM_BUILDS, READ_MODES, REPORT_BUILD, SEQUENTIAL_BUILD, SPARSE_BUILD, STANDARD_BUILD, STANDARD_BUILDS, STANDARD_GUEST, STANDARD_VMM)

WAKE_BUILDS = ('standard-kvm-wake', *INDEXED_BUILDS)
EXPEDITED_BUILDS = ('standard-kvm-handoff', *WAKE_BUILDS)
HANDOFF_MODES = {
    "journal": ("2", "N"),
    "discard": ("2", "Y"),
    "indexed": ("3", "Y"),
    "indexed-only": ("3", "N"),
    "resident-discard": ("0", "Y"),
}


def _buffered_wake(target):
    return (target.get("optimization_build") in WAKE_BUILDS
            and target.get("ram_lower") == "buffered" and target.get("guest_expedited") is True)


def check_clear(target, flags, *, bpo=False):
    """Guest checkpoint eviction is exclusive to the S control on this build."""
    supported = (CLEAR_BUILD, BATCHED_REPORT_BUILD) if bpo else (CLEAR_BUILD,)
    if (target.get("backend") != STATIC or target.get("optimization_build") not in supported
            or not _buffered_wake(target) or flags != {"clear_cache": "Y"}):
        raise ValueError("guest clearing requires S on buffered expedited clear without other controls")


def check_handoff(target, flags):
    """Only the indexed guest supports modes 3 and disposal with the resident scan."""
    if target.get("backend") != IDAX or not _buffered_wake(target):
        raise ValueError("handoff experiments require C on buffered expedited wake, indexed, firstread, bulk, readahead, stream, clear, demand or readaround")
    if (set(flags) != {"handoff_mode", "discard_handoff"}
            or (flags["handoff_mode"], flags["discard_handoff"]) not in HANDOFF_MODES.values()):
        raise ValueError("unknown handoff experiment")
    if flags["handoff_mode"] != "2" and target["optimization_build"] not in INDEXED_BUILDS:
        raise ValueError("this handoff experiment requires the indexed guest")


def _supported_backend(target, backend):
    """S and M use the same complete installation as C."""
    return backend == IDAX or (backend in (STATIC, DEMAND) and _buffered_wake(target))


def ram_policy(target, profile):
    if (_supported_backend(target, profile["name"]) and target.get("optimization_build") in RAM_BUILDS
            and target.get("fair") is True and target.get("branching_zero") is True
            and target.get("host_source") == "off"):
        if "ram_lower" not in target:
            return "direct"
        if target["ram_lower"] == "buffered":
            return "buffered"
    if "ram_lower" in target:
        raise ValueError("RAM lower override requires a dedicated integrated build")
    return None


def policy(target, backend):
    ram = ram_policy(target, {"name": backend})
    build = target.get("optimization_build")
    if "guest_expedited" in target and (
            target["guest_expedited"] is not True or ram != "buffered"
            or build not in EXPEDITED_BUILDS or "handoff" not in DERIVATIVES.get(build, ())):
        raise ValueError("guest expedited RCU requires buffered handoff, wake, indexed, firstread, bulk, readahead, stream, clear, demand or readaround")
    if build in (RESTORE_BUILD, COLD_BUILD, FAST_BUILD, SEQUENTIAL_BUILD, *RAM_BUILDS):
        if target.get("restore_order") != "longest":
            raise ValueError("restore experiment requires longest-first ordering")
    elif "restore_order" in target:
        raise ValueError("restore ordering requires a dedicated build")
    if build not in (HOST_BUILD, *STANDARD_BUILDS) and not {"host_source", "standard_prefault"} & target.keys():
        return None
    mode = target.get("host_source")
    strategy = target.get("standard_prefault")
    if build in STANDARD_BUILDS:
        if mode != "off" or not (
                (build == STANDARD_VMM and strategy == "hints") or
                (build == RESTORE_BUILD and strategy in ("read", "mmap", "both")) or
                (build == COLD_BUILD and strategy in COLD_MODES) or
                (build == FAST_BUILD and isinstance(strategy, str) and strategy in FAST_MODES) or
                (build in (SEQUENTIAL_BUILD, SPARSE_BUILD, REPORT_BUILD) and strategy == "fastlookup") or
                (build in (AHEAD_BUILD, *COMBINED_BUILDS) and strategy == "ahead") or
                (build == STANDARD_BUILD and strategy in ("off", "read", "mmap", "both"))):
            raise ValueError("standard prefault needs a dedicated build and host source off")
    elif build != HOST_BUILD or "standard_prefault" in target:
        raise ValueError("unexpected host source build or prefault policy")
    if (not _supported_backend(target, backend) or mode not in ("on", "off")
            or target.get("fair") is not True or target.get("branching_zero") is not True
            or target.get("drop_host_caches", False) is not False or target.get("cpu_frequency_settings")
            or any(k in target for k in ("capture_options", "version_mode", "idax_require_kvm_source"))):
        raise ValueError("expected an explicit KVM source policy on a compatible integrated build")
    return mode


def validate_advice(strategy, advice, stats):
    """Reconcile live optional work against the device-wide ioctl counters."""
    counted = ("standard", "bytes", "interrupted", "partial", "failed", "stalled")
    keys = {*counted, "requests", "requested", "skipped", "clipped", "submitted", "aborted", "ns"}
    if strategy not in ("hints", *STANDARD_GUEST) or set(advice) != {"hints", "read", "mmap"}:
        raise ValueError("unexpected advice counters")
    file_keys = {"file_calls", "file_bytes", "file_failed", "file_ns"}
    if strategy in (*COLD_MODES, "ahead"):
        keys.update(file_keys)
    for kind, a in advice.items():
        allowed = strategy != "off" and (kind == "hints" or strategy in ("both", kind, *COLD_MODES, *READ_MODES))
        file_only = kind == "mmap" and strategy == "file"
        limit = 16 if kind == "hints" or (kind == "mmap" and strategy == "near") else 512
        if (set(a) != keys or any(type(value) is not int or value < 0 for value in a.values())
                or (not allowed and any(a.values()))
                or a["requested"] != a["skipped"] + a["clipped"] + a["submitted"]
                or a["bytes"] != a["submitted"] or a["aborted"]
                or a["standard"] != (0 if file_only else a["requests"]) + a["partial"] + a["interrupted"]
                or (a["submitted"] != 0 if file_only else not
                    a["requests"] * 4096 <= a["submitted"] <= a["requests"] * 4096 * limit)):
            raise ValueError("inconsistent standard prefault advice " + kind)
        if strategy == "ahead":
            calls, length = a["file_calls"], a["file_bytes"]
            if (a["file_failed"] or calls > a["requests"] or length > a["submitted"]
                    or not calls * 4 * 4096 <= length <= calls * 512 * 4096 or length % 4096
                    or (not calls and a["file_ns"]) or (kind == "hints" and calls)
                    or (kind != "hints" and not (a["requests"] - calls) * 4096
                        <= a["submitted"] - length <= (a["requests"] - calls) * 3 * 4096)):
                raise ValueError("inconsistent advice on accepted KVM ranges")
        if strategy in COLD_MODES:
            if kind != "mmap":
                if any(a[k] for k in file_keys):
                    raise ValueError("file advice outside mapped data")
            elif (a["file_calls"] != a["requests"] or a["file_failed"] or a["skipped"]
                  or a["file_bytes"] != a["requested"]
                  or not a["requests"] * 8192 <= a["file_bytes"] <= a["requests"] * 4096 * 512
                  or (not file_only and a["submitted"] < a["requests"] * 8192)):
                raise ValueError("inconsistent file advice")
    for key in counted:
        restored = stats["restore"][1] if key == "bytes" and stats["restore"] else 0
        if sum(a[key] for a in advice.values()) + restored > stats[key]:
            raise ValueError("advice exceeds KVM totals for " + key)


def host_parameters(target, profile, lease):
    if not policy(target, profile["name"]):
        return lease(profile)
    # Never write the system-wide KSM controls. Check each VMM's enrollment instead.
    run = Path("/sys/kernel/mm/ksm/run")
    if profile["ksm"] or profile["ksm_settings"]:
        raise ValueError("KSM enabled for host source experiment")
    return nullcontext({str(run): run.read_text().strip()})


def validate(mode, cold, row):
    s = row["stats"]
    enabled = mode == "on"
    ops = s["private"]
    if (mode not in ("on", "off") or row["source_hints"] is not enabled
            or row["restoring"] or row["memslots"] != 1 or row["bound"] <= 0
            or s["binds"] < row["bound"] or len(ops) != 8 or s["errors"]
            or (enabled and (ops[5] != 1 or ops[0] != s["binds"]))
            or (not enabled and any(ops))):
        raise ValueError("KVM source policy or binding mismatch")
    restore = s["restore"]
    if (s["failed"] or s["stalled"] or (restore is None) != cold
            or (not cold and (restore[0] != 131072 or not 0 <= restore[1] <= min(restore[0], s["bytes"])))):
        raise ValueError("standard prefault or restore budget mismatch")
    if row.get("standard_prefault") in READ_MODES:
        expected = READ_MODES[row["standard_prefault"]][1]
        if (row.get("fast_order") is not expected or type(row.get("fast_order_used")) is not bool
                or (row["fast_order_used"] and (cold or not expected or restore[1] != 131072 or s["standard"] < 1))):
            raise ValueError("invalid fast restore policy")
    elif "fast_order" in row or "fast_order_used" in row:
        raise ValueError("unexpected fast restore policy")
    if "standard_prefault" in row or "advice" in row:
        if enabled:
            raise ValueError("private calls enabled on standard build")
        validate_advice(row["standard_prefault"], row["advice"], s)


def handoff_reads(row, cold, stage, *, enabled=True):
    """Validate first-batch advice independently of the restore budget."""
    counters = row["stats"].get("handoff_reads")
    if (not isinstance(counters, dict)
            or set(counters) != {"batches", "ranges", "bytes", "skipped", "failed", "ns"}
            or not all(type(v) is int and v >= 0 for v in counters.values())):
        raise ValueError("missing or malformed cold handoff counters")
    calls = counters["ranges"]
    if (counters["batches"] > 1 or calls > 64 or counters["failed"] > calls
            or not calls * 4096 <= counters["bytes"] <= 4 << 20
            or (counters["bytes"] | counters["skipped"]) % 4096
            or (not calls and counters["bytes"])
            or (counters["skipped"] and calls < 64 and counters["bytes"] < 4 << 20)
            or (not enabled or not cold or stage != "exit" or not counters["batches"]) and any(counters.values())):
        raise ValueError("unexpected cold handoff activity")
    return counters


def check_base_policy(build, stats):
    features = DERIVATIVES.get(build, ())
    if "base" not in features:
        return
    sequential = "readaround" in features
    fields = ("base_normal", "base_failed", "base_sequential") if sequential else ("base_normal", "base_failed")
    expected = (0, 0, 1) if sequential else (1, 0)
    if (any(type(stats.get(k)) is not int for k in fields) or tuple(stats[k] for k in fields) != expected
            or (not sequential and "base_sequential" in stats)):
        raise ValueError("base demand readahead missing or failed")


def sample(backend, vm, cold, stage):
    from page_chain_audit import control
    session = backend.session
    pid = vm["pid"]
    proc = Path("/proc", str(pid))
    if not session.binding.owned(pid) or not (proc / "exe").samefile(session.target["artifacts"]["firecracker"]):
        raise ValueError("unowned host policy reader")
    mode = session.target["host_source"]
    strategy = session.target.get("standard_prefault")
    flags = (proc / "environ").read_bytes().split(b"\0")
    required = [v for v in flags if v.startswith(b"IDAX_REQUIRE_KVM_SOURCE=")]
    prefault = [v for v in flags if v.startswith(b"IDAX_STANDARD_PREFAULT=")]
    if (f"IDAX_HOST_SOURCE={mode}".encode() not in flags
            or prefault != ([f"IDAX_STANDARD_PREFAULT={strategy}".encode()] if strategy else [])
            or required != ([b"IDAX_REQUIRE_KVM_SOURCE=1"] if mode == "on" else [])):
        raise ValueError("service did not propagate KVM source policy")
    ksm = dict(line.replace(":", "").split() for line in (proc / "ksm_stat").read_text().splitlines())
    if ksm["ksm_merge_any"] != "no" or ksm["ksm_mergeable"] != "no" or int(ksm["ksm_merging_pages"]):
        raise ValueError("VMM participating in KSM")
    row = control(proc / "cwd/idax.sock", {"op": "query", "host_stats": True})
    if "handoff" in DERIVATIVES.get(session.target.get("optimization_build"), ()):
        handoff_reads(row, cold, stage, enabled=session.profile["name"] == IDAX)
    if "holes" in DERIVATIVES.get(session.target.get("optimization_build"), ()):
        entries = [s.split(b"=", 1)[1] for s in flags if s.startswith(b"IDAX_RESTORE_ZERO=")]
        ranges = json.loads(entries[0]) if entries else []
        if (len(entries) > 1 or len(ranges) > 128 or (entries and cold)
                or sum(n for _, n in ranges) != row.get("anonymous_zero_bytes")):
            raise ValueError("RAM ZERO scope or installed byte count mismatch")
    check_base_policy(session.target.get("optimization_build"), row["stats"])
    if stage == "exit" and cold and "IDAX_FORK_TIMELINE" in session.profile["env"]:
        # A stopped prefix leaves its only cut on the cold parent. Inspect it
        # outside child FORK intervals. No page contents or extra tool actions.
        state = control(proc / "cwd/idax.sock", {"op": "query"})["state"]
        row["saved_hints"] = state["hints"]
    with (backend.output / "host-source.jsonl").open("a") as stream:
        stream.write(json.dumps(dict(row, mode=mode, cold=cold, stage=stage, pid=pid, ksm=ksm)) + "\n")
    if row.get("standard_prefault") != strategy or row.get("restore_order") != session.target.get("restore_order"):
        raise ValueError("wrong VMM standard prefault policy")
    validate(mode, cold, row)
