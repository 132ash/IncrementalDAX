"""Check the dedicated host-source and fast-mode targets and their read policies."""
from copy import deepcopy

import pytest

from evaluation.checkpoint.files import ept, refault
from evaluation.workloads.runner.backends import HOST_BUILD, IDAX, STATIC, FAST_BUILD, FAST_MODES, RESTORE_BUILD
from evaluation.workloads.runner.vm.damon import standard_guest
from evaluation.workloads.runner.vm.host_source import policy, validate
from evaluation.workloads.tests.cli import init_target


@pytest.mark.parametrize("mode", ["on", "off"])
def test_dedicated_c_target(tmp_path, mode):
    folder = tmp_path / mode
    target = init_target(folder, "--host-source", mode)
    assert policy(target, IDAX) == mode
    assert target["optimization_build"] == HOST_BUILD
    with pytest.raises(ValueError):
        policy(target, STATIC)
    for change in (dict(host_source="auto"), dict(optimization_build="opt19-next"),
                   dict(fair=False), dict(idax_require_kvm_source=False), dict(version_mode="off"),
                   dict(cpu_frequency_settings={"test": 1}), dict(drop_host_caches=True)):
        with pytest.raises(ValueError):
            policy(target | change, IDAX)
    del target["host_source"]
    with pytest.raises(ValueError):
        policy(target, IDAX)
    assert policy(dict(optimization_build="opt19-next"), IDAX) is None


def test_off_rejects_even_a_failed_probe_and_short_progress():
    row = dict(source_hints=False, memslots=1, restoring=False, bound=2,
               stats=dict(private=[0] * 8, binds=2, errors=0, bytes=131072,
                          restore=[131072, 131072], stalled=0, failed=0, standard=3))
    validate("off", False, row)
    for change in (dict(private=[0] * 5 + [1, 0, 0]), dict(bytes=65536), dict(restore=[0, 0]),
                   dict(stalled=1), dict(failed=1), dict(errors=1), dict(binds=1)):
        with pytest.raises(ValueError):
            validate("off", False, row | {"stats": row["stats"] | change})
    with pytest.raises(ValueError):
        validate("off", True, row)
    with pytest.raises(ValueError):
        validate("on", False, row)
    enabled = deepcopy(row)
    enabled["source_hints"] = True
    with pytest.raises(ValueError):
        validate("on", False, enabled)
    enabled["stats"]["private"] = [2, 0, 0, 0, 6, 1, 0, 0]
    validate("on", False, enabled)


def test_frozen_refault_pair():
    from evaluation.checkpoint.files.run import scenario

    files, jobs, waves = scenario("refault", "C")
    assert files == {"tiny": ("make", 4)}
    assert list(jobs) == ["base", "writer", "preadL", "preadR", "mmapL", "mmapR", "shuffleL", "shuffleR"]
    for wave in waves[2:]:
        assert len(wave["paths"]) == 2 and {p["parent"] for p in wave["paths"]} == {"writer"}
    assert set(waves[-1]["release"]) == {"base", "writer"}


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
    target = init_target(batch, "--standard-fast", mode)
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
