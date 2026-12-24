"""No VM needed. Check routing, accounting, and rejecting mixed O/B artifacts."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess

import pytest

from evaluation.checkpoint.files.run import diagnostic_module
from evaluation.workloads.runner.backends import HOST_BUILD, IDAX, RESTORE_BUILD, STATIC, STANDARD_BUILD, STANDARD_VMM
from evaluation.workloads.runner.vm.damon import standard_guest
from evaluation.workloads.runner.vm.host_source import policy, validate

RUN = Path(__file__).resolve().parents[3] / "evaluation/run.sh"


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
