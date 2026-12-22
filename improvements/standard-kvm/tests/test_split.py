"""Offline guards against accepting partial traces as fast writes."""
from importlib import import_module

import pytest

ept = import_module("improvements.standard-kvm.results.split.ept")
summary = import_module("improvements.standard-kvm.results.split.recompute")


def test_fault_pairing_and_frame_union():
    # Two functions touch the same synthetic 4 KiB guest frame.
    entry = "kvm_entry", ""
    stop = "kvm_exit", "reason CPUID "
    events = [(0, *entry)]
    for n, start in enumerate((1, 12)):
        events.extend([(start, "kvm_exit", f"reason EPT_VIOLATION rip 0x{n} info1 0x1 "),
                       (start, "kvm_page_fault", f"rip 0x{n} address 0x{n} error_code 0x1"),
                       (start+10, *entry)])
    events.append((23, *stop))
    ranges = {"copy": range(1), "fault_in": range(1, 2)}
    row = ept.phase(events, ranges, 0)
    assert row["ept"] == row["ept_ge10_count"] == 2
    assert row["ept_us"] == row["ept_ge10_us"] == 20
    assert row["copy_or_fault_in_read_gfns"] == 1
    with pytest.raises(ValueError, match="Unpaired"):
        ept.phase(events[:2] + events[3:], ranges, 0)


def test_trace_overrun():
    with pytest.raises(ValueError, match="Incomplete"):
        ept.windows("# entries-in-buffer/entries-written: 0/1", 1)
    with pytest.raises(ValueError, match="lost trace"):
        list(summary.functions(dict(kept=0, written=0), "write"))


def test_writer_migration():
    events = ["# entries-in-buffer/entries-written: 3/3"]
    for m in (2, 3, 4):
        events.append(f"fc_vcpu {m%2}-7 (7) [0] ..... 1.000000: kvm_cpuid: func 4f49440{m} idx 0 test")
    with pytest.raises(ValueError, match="migrated"):
        ept.windows("\n".join(events), 7)
