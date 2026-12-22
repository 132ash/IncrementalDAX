"""Bound cold-parent file advice independently of the restore settings."""
import json
from pathlib import Path
import subprocess

import pytest

from evaluation.workloads.runner.backends import IDAX
from evaluation.workloads.runner.vm.host_source import handoff_reads, policy, ram_policy


@pytest.mark.parametrize("name", ["handoff", "handoff-placement"])
def test_parent_build_is_explicit(tmp_path, name):
    target = tmp_path / "vm"
    run = Path(__file__).resolve().parents[3] / "evaluation/run.sh"
    subprocess.run([run, "init", target, "--standard-" + name, "buffered"], check=True)
    cfg = json.loads((target / "target.json").read_bytes())
    assert (cfg["optimization_build"], policy(cfg, IDAX)) == ("standard-kvm-" + name, "off")
    assert ram_policy(cfg, {"name": IDAX}) == "buffered"
    for edit in (dict(host_source="on"), dict(standard_prefault="both"), dict(restore_order=None)):
        with pytest.raises(ValueError):
            policy(cfg | edit, IDAX)


def test_cold_handoff_counters():
    advice = dict(batches=1, ranges=64, bytes=4 << 20, skipped=4096, failed=1, ns=800)
    row = dict(stats=dict(handoff_reads=advice))
    assert handoff_reads(row, True, "exit") == advice
    for cold, stage in [(False, "exit"), (True, "ready"), (False, "ready")]:
        handoff_reads(dict(stats=dict(handoff_reads=dict.fromkeys(advice, 0))), cold, stage)
        with pytest.raises(ValueError):
            handoff_reads(row, cold, stage)
    for bad in (dict(batches=0), dict(batches=2), dict(ranges=65), dict(bytes=4096),
                dict(bytes=(4 << 20) + 4096), dict(skipped=1), dict(ranges=2, bytes=8192), dict(failed=65), dict(batches=True)):
        with pytest.raises(ValueError):
            handoff_reads(dict(stats=dict(handoff_reads=advice | bad)), True, "exit")


def test_trace_excludes_other_files_and_boundaries():
    from importlib import import_module
    import os

    mod = import_module("improvements.standard-kvm.tests.parent_wait")
    source = [os.makedev(8, 3), 42]
    cap = dict(bindings=[dict(kind=0, binding=0, slot=0, generation=1, offset=0, identity=source)],
               guest_root=dict(base_identity=source), stages=dict(prepare_source_calls=1))
    vm = dict(sandbox_id="v", cold=True, root_sources=[dict(role="lower", device=source[0], inode=42)])
    result = dict(rollout_start_monotonic_ns=0, evidence=dict(vms=[vm]), events=[
        dict(kind="START", branch_id="base", sandbox_id="v"),
        dict(kind="SNAPSHOT", branch_id="base", end_ns=10**9, dax=dict(capture=cap)),
        dict(kind="RETIRE", branch_id="base", start_ns=2*10**9)])
    trace = """# entries-in-buffer/entries-written: 5/5
1.0: mm_filemap_fault: dev=8:3 ino=2a ofs=0
1.1: mm_filemap_fault: dev=8:3 ino=2a ofs=0
1.2: mm_filemap_fault: dev=8:4 ino=2a ofs=4096
1.3: mm_filemap_add_to_page_cache: dev 8:3 ino 2a ofs=0 order=1
2.0: mm_filemap_fault: dev=8:3 ino=2a ofs=8192"""
    samples = [(10**9 + i, [["R", "0", i, 0, []]] * 2) for i in (1, 2)]
    record = mod.summarize(result, samples, trace)
    assert (record["lower_faults"], record["unique"], record["lower_insertions"], record["other"]) == (1, 1, 2, 1)
    with pytest.raises(ValueError):
        mod.summarize(result, samples, trace.replace("5/5", "5/6"))
    cap["bindings"][0]["generation"] = 2
    with pytest.raises(ValueError):
        mod.summarize(result, samples, trace)


def test_scheduler_sample_only_pairs_owned_tap():
    from importlib import import_module
    flow = import_module("improvements.standard-kvm.tests.parent_wait").flow
    sample = [(ts, [[ts, 0], [ts, 1]]) for ts in (1, 2, 3)]
    calls = [
        "vmm-10 [008] ..... 1.0: sys_readv(fd: 0x2, vec: 0)",
        "vmm-11 [008] ..... 1.1: sys_writev(fd: 0x3, vec: 0)",
        "vmm-11 [008] ..... 1.2: sys_writev -> 0x10",
        "vmm-10 [008] ..... 1.3: sys_readv -> 0x10",
        "vmm-10 [008] ..... 1.4: sys_readv(fd: 0x2, vec: 0)",
        "vmm-10 [008] ..... 1.5: sys_readv -> 0xfffffffffffffff5",
    ]
    result = flow(calls, 2, 10**9, 2*10**9, sample)
    assert result["tap"] == [["readv", 300000000]] and result["cpu_ns"] == 4
    with pytest.raises(ValueError):
        flow(calls, 5, 10**9, 2*10**9, sample)
