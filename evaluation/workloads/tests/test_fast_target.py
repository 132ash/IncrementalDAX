"""A fast-mode target must select the matching VMM and the observed read policy."""
import json
from pathlib import Path
from subprocess import run

import pytest

from evaluation.checkpoint.files import ept, refault
from evaluation.workloads.runner.backends import FAST_BUILD, FAST_MODES, IDAX, RESTORE_BUILD
from evaluation.workloads.runner.vm.damon import standard_guest
from evaluation.workloads.runner.vm.host_source import policy, validate

RUN = Path(__file__).resolve().parents[3] / "evaluation/run.sh"


def test_only_diagnostics_observe_policy_and_read_counters():
    trace = "vm [009] foo kvm_page_fault: foo address 0x1123 x\nvm [008] foo kvm_page_fault: a address 0x3123 x"
    before = {8: {800000: 1, 1800000: 8}, 9: {800000: 2}}
    after = {8: {800000: 1, 1800000: 10}, 9: {800000: 4}}
    assert ept.fault_cpus(trace, {12288}, before, after) == dict(
        ept_cpus=1, policy_min_khz=1800000, policy_max_khz=1800000)
    assert ept.fault_cpus(trace, {12288}, {}, after) == dict(ept_cpus=1)
    for order in refault.ORDERS:
        orig, probe = [refault.read_command(order, fast) for fast in (False, True)]
        compile(probe, "fast-counters", "exec")
        assert "standard_read_counts" not in orig
        assert probe.split("start = clock()")[1].split("end = clock()")[0] == (
            orig.split("start = clock()")[1].split("end = clock()")[0])


@pytest.mark.parametrize("mode", FAST_MODES)
def test_explicit_fast_build_and_guest(tmp_path, mode):
    batch = tmp_path / mode
    run([RUN, "init", batch, "--standard-fast", mode], check=True)
    target = json.loads((batch / "target.json").read_bytes())
    assert target["optimization_build"] == FAST_BUILD and policy(target, IDAX) == "off"
    for change in (dict(optimization_build=RESTORE_BUILD), dict(standard_prefault="both"),
                   dict(host_source="on"), dict(restore_order=None)):
        with pytest.raises(ValueError):
            policy(target | change, IDAX)
    bits, _ = FAST_MODES[mode]
    boot = "native_cache.standard_prefault=3"
    if bits != "0":
        boot += " native_cache.standard_read_opt=" + bits
    cache = dict(standard_prefault="3", standard_read_opt=bits, demand_batch="Y")
    standard_guest(mode, dict(cmdline=boot, native_cache=cache))
    with pytest.raises(ValueError):
        standard_guest(mode, dict(cmdline=boot, native_cache=cache | dict(standard_read_opt="4")))
    with pytest.raises(ValueError):
        standard_guest(mode, dict(cmdline=boot + " native_cache.standard_read_opt=0", native_cache=cache))


def test_restore_dispatch_and_used_are_distinct():
    zero = dict.fromkeys(("requests", "requested", "skipped", "clipped", "submitted", "standard",
                          "bytes", "interrupted", "partial", "failed", "stalled", "aborted", "ns"), 0)
    stats = dict(restore=[131072, 131072], bytes=131072, standard=1, partial=0, interrupted=0, errors=0,
                 failed=0, stalled=0, private=[0]*8, binds=1)
    row = dict(source_hints=False, bound=1, restoring=False, memslots=1, stats=stats,
               standard_prefault="restore", fast_order=True, fast_order_used=True,
               advice=dict.fromkeys(("hints", "read", "mmap"), zero))
    validate("off", False, row)
    validate("off", False, row | dict(fast_order_used=False))
    for change in (dict(standard_prefault="lookup"), dict(fast_order=False), dict(fast_order_used=1),
                   dict(standard_prefault="both"), dict(stats=stats | dict(restore=[131072, 4096]))):
        with pytest.raises(ValueError):
            validate("off", False, row | change)
