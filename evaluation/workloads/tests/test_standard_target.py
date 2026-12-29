"""No VM needed. Check routing, accounting, and rejecting mixed O/B artifacts."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess

import pytest

from evaluation.checkpoint.files.run import diagnostic_module
from evaluation.workloads.runner.backends import (CLEAR_BUILD, DEMAND, DEMAND_BUILD, HOST_BUILD, HOST_PARENT, IDAX, INDEXED_BUILD,
                                                 READAROUND_BUILD, RESTORE_BUILD, STATIC, STANDARD_BUILD, STANDARD_VMM,
                                                 STREAM_BUILD, UPSTREAM, get_profile)
from evaluation.workloads.runner.vm.damon import standard_guest
from evaluation.workloads.runner.vm.host_source import (HANDOFF_MODES, check_base_policy, check_handoff, handoff_reads,
                                                        policy, ram_policy, validate)
from evaluation.workloads.runner.vm.target import resolve_target

RUN = Path(__file__).resolve().parents[3] / "evaluation/run.sh"


@pytest.mark.parametrize("build", ["wake", "indexed", "readahead", "stream", "clear", "demand", "readaround"])
def test_wake_ablation_uses_the_same_host_ram_and_guest(tmp_path, build):
    batch = tmp_path / build
    subprocess.run([RUN, "init", batch, "--standard-" + build, "buffered", "--guest-expedited"], check=True)
    target = json.loads((batch / "target.json").read_bytes())
    assert target["optimization_build"] == "standard-kvm-" + build
    full = get_profile(IDAX, fair=True)
    for backend in (STATIC, DEMAND, IDAX):
        profile = get_profile(backend, fair=True)
        assert policy(target, backend) == "off" and ram_policy(target, profile) == "buffered"
        assert profile["env"] == full["env"] | {
            "IDAX_INCREMENTAL_DAX": "off" if backend == STATIC else "on",
            "IDAX_CAPTURE_HANDOFF": "on" if backend == IDAX else "off",
        }
    with pytest.raises(ValueError):
        policy(target, UPSTREAM)
    for backend in (STATIC, DEMAND):
        for key in ("ram_lower", "guest_expedited"):
            with pytest.raises(ValueError):
                policy({k: v for k, v in target.items() if k != key}, backend)
        for edit in (dict(host_source="on"), dict(optimization_build="standard-kvm-handoff"),
                     dict(standard_prefault="both"), dict(restore_order=None), dict(fair=False)):
            with pytest.raises(ValueError):
                policy(target | edit, backend)


@pytest.mark.parametrize(("build", "feature"), [
    (INDEXED_BUILD, "indexed"), (STREAM_BUILD, "stream"), (CLEAR_BUILD, "clear"), (DEMAND_BUILD, "demand"), (READAROUND_BUILD, "readaround")])
def test_install_requires_its_own_kernel_feature(tmp_path, monkeypatch, build, feature):
    from IDAX_sandbox.scripts import configure

    batch = tmp_path / feature
    subprocess.run([RUN, "init", batch, "--standard-" + feature, "buffered", "--guest-expedited"], check=True)
    target = json.loads((batch / "target.json").read_bytes())
    target["idax_root"] = str(tmp_path)
    # An otherwise complete parent manifest cannot be relabeled as a new guest.
    record = dict(build=build, restore_order="longest", local=True, keyboard=True, publish=True,
                  lean=True, quick=True, slim=True, handoff=True, wake=True)
    if build in (STREAM_BUILD, CLEAR_BUILD, DEMAND_BUILD, READAROUND_BUILD):
        record.update(indexed=True, firstread=True, base=True)
    if build in (CLEAR_BUILD, DEMAND_BUILD, READAROUND_BUILD):
        record.update(stream=True)
    for parent in ("standard", "restore", "fast", "sequential", "sparse", "ahead", "report", "combined"):
        record[parent + "_build_id"] = "e" * 64
    for key in ("sequential", "sparse", "ahead", "report", "combined", "fast_path"):
        record[key] = True

    def artifacts(backend, path):
        assert path == tmp_path / "build" / build / "integrated/build-manifest.json"
        return (dict(host_source_policy=1, parent_build_id=HOST_PARENT, standard_kvm=record,
                     build_id="test", expected_release_prefix="guest", artifacts={"kernel": {"sha256": "a" * 64}},
                     envd_version="test", tools_version="test"),
                dict(kernel="kernel", server="server", aenv="cli"))

    monkeypatch.setattr(configure, "runtime_artifacts", artifacts)
    with pytest.raises(ValueError, match="tuning feature " + feature):
        resolve_target(IDAX, target)
    record[feature] = True
    assert resolve_target(IDAX, target)["optimization_build"] == build
    if build in (STREAM_BUILD, CLEAR_BUILD, DEMAND_BUILD, READAROUND_BUILD):
        required = "base" if build == STREAM_BUILD else "stream"
        del record[required]
        with pytest.raises(ValueError, match="tuning feature " + required):
            resolve_target(IDAX, target)


def test_base_mapping_policy_is_bound_to_the_installed_build():
    normal = dict(base_normal=1, base_failed=0)
    sequential = dict(base_normal=0, base_failed=0, base_sequential=1)
    check_base_policy(STREAM_BUILD, normal)
    check_base_policy(READAROUND_BUILD, sequential)
    for invalid in (sequential, normal | dict(base_sequential=0)):
        with pytest.raises(ValueError, match="base demand"):
            check_base_policy(STREAM_BUILD, invalid)
    for invalid in (normal, sequential | dict(base_sequential=True), sequential | dict(base_failed=1),
                    sequential | dict(base_normal=1), sequential | dict(base_sequential=0)):
        with pytest.raises(ValueError, match="base demand"):
            check_base_policy(READAROUND_BUILD, invalid)


@pytest.mark.parametrize("build", [INDEXED_BUILD, STREAM_BUILD, CLEAR_BUILD, DEMAND_BUILD, READAROUND_BUILD])
def test_indexed_handoff_requires_a_compatible_guest_and_complete_switch_pair(build):
    assert HANDOFF_MODES == {"journal": ("2", "N"), "discard": ("2", "Y"), "indexed": ("3", "Y"),
                             "indexed-only": ("3", "N"), "resident-discard": ("0", "Y")}
    target = dict(backend=IDAX, optimization_build=build, ram_lower="buffered", guest_expedited=True)
    wake = target | dict(optimization_build="standard-kvm-wake")
    for mode, discard in HANDOFF_MODES.values():
        flags = dict(handoff_mode=mode, discard_handoff=discard)
        check_handoff(target, flags)
        if mode == "2":
            check_handoff(wake, flags)
        else:
            with pytest.raises(ValueError, match="indexed guest"):
                check_handoff(wake, flags)
        for edit in (dict(backend=STATIC), dict(backend=DEMAND), dict(ram_lower="direct"),
                     dict(guest_expedited=False), dict(optimization_build="standard-kvm-handoff")):
            with pytest.raises(ValueError):
                check_handoff(target | edit, flags)
    for flags in (dict(discard_handoff="Y"), dict(handoff_mode="3"),
                  dict(handoff_mode="1", discard_handoff="Y")):
        with pytest.raises(ValueError, match="unknown handoff"):
            check_handoff(target, flags)


def test_disabled_handoff_forbids_cold_file_advice():
    counters = dict(batches=0, ranges=0, bytes=0, skipped=0, failed=0, ns=0)
    row = dict(stats=dict(handoff_reads=counters))
    handoff_reads(row, True, "exit", enabled=False)
    counters.update(batches=1, ranges=1, bytes=4096)
    with pytest.raises(ValueError, match="handoff"):
        handoff_reads(row, True, "exit", enabled=False)


@pytest.mark.parametrize(("mode", "guest"), [
    ("hints", None), ("off", "0"), ("read", "1"), ("mmap", "2"), ("both", "3")])
def test_candidate_route_and_guest_readback(tmp_path, mode, guest):
    batch = tmp_path / mode
    subprocess.run([RUN, "init", batch, "--standard-kvm", mode], check=True)
    target = json.loads((batch / "target.json").read_bytes())
    assert target["standard_prefault"] == mode
    assert policy(target, IDAX) == "off"
    assert target["optimization_build"] == (STANDARD_BUILD if guest else STANDARD_VMM)
    for bad in (dict(host_source="on"), dict(standard_prefault=None), dict(optimization_build=HOST_BUILD),
                dict(optimization_build=STANDARD_VMM if guest else STANDARD_BUILD)):
        with pytest.raises(ValueError):
            policy(target | bad, IDAX)
    with pytest.raises(ValueError):
        policy(target, STATIC)
    cache = dict(demand_batch="Y")
    args = ""
    if guest:
        cache.update(standard_prefault=guest)
        if mode != "off":
            args = "native_cache.standard_prefault=" + guest
    data = dict(native_cache=cache, cmdline=args)
    standard_guest(mode, data)
    for bad in (data | dict(cmdline=args + " native_cache.standard_prefault=3"),
                data | dict(native_cache=cache | dict(demand_batch="N")),
                data | dict(native_cache=cache | dict(standard_prefault="4"))):
        with pytest.raises(ValueError):
            standard_guest(mode, bad)


def test_restore_order_requires_a_distinct_guest_and_vmm_pair(tmp_path):
    for mode in ("read", "mmap", "both"):
        batch = tmp_path / mode
        subprocess.run([RUN, "init", batch, "--standard-restore", mode], check=True)
        target = json.loads((batch / "target.json").read_bytes())
        assert policy(target, IDAX) == "off"
        assert target["optimization_build"] == RESTORE_BUILD
        assert target["standard_prefault"] == mode and target["restore_order"] == "longest"
        for bad in (dict(restore_order="original"), dict(host_source="on"), dict(standard_prefault="off"),
                    dict(standard_prefault="hints"), dict(optimization_build=STANDARD_BUILD)):
            with pytest.raises(ValueError):
                policy(target | bad, IDAX)
        del target["restore_order"]
        with pytest.raises(ValueError):
            policy(target, IDAX)


@pytest.mark.parametrize("mode", ["file", "near"])
def test_bounded_file_advice_has_separate_counters_and_build(tmp_path, mode):
    root = tmp_path / mode
    subprocess.run([RUN, "init", root, "--standard-cold", mode], check=True)
    target = json.loads((root / "target.json").read_bytes())
    assert policy(target, IDAX) == "off" and target["optimization_build"] == "standard-kvm-cold"
    for bad in (dict(optimization_build=RESTORE_BUILD), dict(standard_prefault="both"),
                dict(host_source="on"), dict(restore_order=None)):
        with pytest.raises(ValueError):
            policy(target | bad, IDAX)
    standard_guest(mode, dict(cmdline="native_cache.standard_prefault=3",
                              native_cache=dict(demand_batch="Y", standard_prefault="3")))
    zero = dict.fromkeys(("requests", "requested", "skipped", "clipped", "submitted", "standard",
                          "bytes", "interrupted", "partial", "failed", "stalled", "aborted", "ns",
                          "file_calls", "file_failed", "file_bytes", "file_ns"), 0)
    size = 64 * 4096
    near = 16 * 4096 if mode == "near" else 0
    stream = zero | dict(requests=1, requested=size, file_calls=1, file_bytes=size,
                         file_ns=16, standard=int(near > 0), bytes=near, submitted=near, clipped=size-near)
    stats = dict(restore=None, bytes=near, standard=int(near > 0), partial=0, interrupted=0, errors=0,
                 failed=0, stalled=0, private=[0] * 8, binds=1)
    row = dict(source_hints=False, bound=1, restoring=False, memslots=1, stats=stats,
               standard_prefault=mode, advice=dict(hints=zero, read=zero, mmap=stream))
    validate("off", True, row)
    for bad in (dict(file_calls=0), dict(file_failed=1), dict(file_bytes=size+4096),
                dict(standard=1, bytes=size, submitted=size, clipped=0)):
        with pytest.raises(ValueError):
            validate("off", True, row | dict(advice=row["advice"] | dict(mmap=stream | bad)))


def test_matching_module_required(tmp_path):
    manifest = tmp_path / "build-manifest.json"
    module = tmp_path / "file_rq.ko"
    module.write_bytes(b"candidate")
    record = dict(build=STANDARD_BUILD, file_rq_sha256=sha256(module.read_bytes()).hexdigest())
    manifest.write_text(json.dumps(dict(standard_kvm=record, build_id="test")))
    target = dict(optimization_build=STANDARD_BUILD, manifest_path=str(manifest), build_id="test")
    assert diagnostic_module(target) == module
    module.write_bytes(b"wrong")
    with pytest.raises(ValueError, match="probe"):
        diagnostic_module(target)


def test_advice_is_scoped_and_additive_to_restore():
    zero = dict.fromkeys(("requests", "requested", "skipped", "clipped", "submitted", "standard",
                          "bytes", "interrupted", "partial", "failed", "stalled", "aborted", "ns"), 0)
    advice = dict.fromkeys(("hints", "read", "mmap"), zero)
    total = dict(restore=[131072, 131072], bytes=196608, standard=4, partial=1, interrupted=1, errors=0,
                 failed=0, stalled=0, private=[0] * 8, binds=2)
    row = dict(source_hints=False, bound=2, restoring=False, memslots=1, stats=total,
               standard_prefault="off", advice=advice)
    validate("off", False, row)
    read = zero | dict(requests=1, requested=65536, submitted=65536, standard=3, bytes=65536,
                       interrupted=1, partial=1, ns=17)
    row["advice"] = advice | dict(read=read)
    for mode in ("off", "mmap", "hints"):
        with pytest.raises(ValueError):
            validate("off", False, row | dict(standard_prefault=mode))
    row["standard_prefault"] = "read"
    validate("off", False, row)
    for bad in (dict(aborted=1), dict(requested=131072), dict(standard=2), dict(bytes=32768)):
        with pytest.raises(ValueError):
            validate("off", False, row | dict(advice=advice | dict(read=read | bad)))
    with pytest.raises(ValueError):
        validate("off", False, row | dict(stats=total | dict(bytes=131072)))
