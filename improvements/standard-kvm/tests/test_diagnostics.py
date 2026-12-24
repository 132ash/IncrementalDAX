from collections import defaultdict
from importlib import import_module

import pytest

from evaluation.checkpoint.files.ept import coordinates, summarize

report = import_module("improvements.standard-kvm.scripts.host_report")
diag = import_module("improvements.standard-kvm.scripts.diagnostics")


def test_gpa_requires_matching_binding_and_generation():
    state = dict(aperture=8192, bindings=[dict(index=0, device=2, inode=3, generation=9,
                                               offset=4096, length=4 << 20)])
    samples = [(i, (2, 3, i * 4096), (0, 9, (i + 1) * 4096)) for i in range(1024)]
    assert min(coordinates(state, samples)) == 12288
    state["bindings"][0]["generation"] += 1
    with pytest.raises(ValueError):
        coordinates(state, samples)


def test_count_ept_only_in_fixture_and_reject_overflow():
    header = "# entries-in-buffer/entries-written: 3/3\n"
    data = "".join(f"kvm_page_fault: vcpu 0 rip 0x0 address 0x{x:x} error_code 0x1\n"
                   for x in (4096, 4112, 8200))
    assert summarize(header + data, {4096}) == dict(ept=2, ept_pages=1, out_of_file=1, missed=0)
    with pytest.raises(ValueError):
        summarize(header.replace("3/3", "3/4") + data, {4096})


def test_private_attempt_on_unknown_tgid_rejected(monkeypatch):
    monkeypatch.setattr(diag, "check_vms", lambda *args: {})
    trace = dict(rc=0, entries=1, written=1, counts={"42": {"4028aee1": 1, "c040aed5": 0}})
    with pytest.raises(ValueError):
        diag.audit_ioctls(None, "off", 0, trace, stale=True)


def test_pairs_use_predeclared_denominators_and_each_primary_observation():
    rows = []
    for i in range(1, 7):
        for mode in (("on", "off") if i % 2 else ("off", "on")):
            x = dict.fromkeys([*report.PRIMARY, *report.SECONDARY, *report.OTHER], 100)
            if mode == "off":
                x.update(seconds=105 if i < 6 else 106, restore_ms=110, cpu_s=130 if i == 1 else 109)
            x.update(read_mib=0, pair=i, graph="g", mode=mode, first_in_pair=(i % 2 == 1) == (mode == "on"),
                     image="i", graph_digest="d", feedback_digest="f")
            rows.append(x)
    tables = defaultdict(list)
    report.compare(rows, tables)
    metrics = {r["metric"]: r for r in tables["summary"]}
    assert metrics["seconds"]["status"] == "mixed"
    assert metrics["restore_ms"]["status"] == "pass"
    assert metrics["cpu_s"]["status"] == "pass"
    assert metrics["read_mib"]["status"] == "incomplete"
    assert "median" not in metrics["read_mib"]
    assert all(row["ratio"] is None for row in tables["pairs"] if row["metric"] == "read_mib")
