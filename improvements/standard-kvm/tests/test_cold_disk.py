import json
from importlib import import_module

import pytest

summarize = import_module("improvements.standard-kvm.results.lifecycle.disk").summarize


def receipt(folder, counters, header="entries-in-buffer/entries-written: 15/15"):
    ms = 1_000_000
    cold = dict(run_id="a", status="PASS", resident_bytes=0, started_ns=0, checked_ns=9 * ms)
    phases = dict(offline=ms, uname=ms, mkdir=ms, uploads=0, files=0, bootstrap_1=ms)
    life = dict(operation="start", sandbox_id="base", start_request_ns=5 * ms,
                start_prepare_ns=4 * ms, start_phases_ns=phases)
    result = dict(run_id="a", status="PASS", rollout_start_monotonic_ns=10 * ms,
                  lifecycle=[life], events=[
                      dict(kind="START", sandbox_id="base", start_ns=0, end_ns=10 * ms),
                      dict(kind="FORK", branch_id="writer", start_ns=15 * ms, end_ns=20 * ms)])
    requests = [[-10, "W", 8192, 0, 1], [-2, "R", 4096, 0, 6], [3, "R", 4096, .5, 5],
                [10, "R", 4096, 0, 1], [1, "R", 4096, 1, 12]]
    for name, data in (("pre-run-backing-residency", cold), ("result", result),
                       ("disk", [header, counters, requests])):
        (folder / f"{name}.json").write_text(json.dumps(data, sort_keys=True))


def test_cold_disk_intervals(tmp_path):
    receipt(tmp_path, {"unfinished": 0})
    rows = {row["stage"]: row for row in summarize(tmp_path)}
    assert rows["zero_residency"]["write_B"] == 8192
    start = rows["START"]
    assert start["parse_audited"] and start["missing_insert"] == 0
    assert (start["reads"], start["read_B"], start["read_queue_ms"]) == (2, 8192, 1.5)
    assert (start["read_service_ms"], start["read_p95_ms"]) == (17, 12)
    assert (start["read_union_ms"], start["read_gt5_count"], start["read_gt5_union_ms"]) == (10, 1, 10)
    assert rows["writer_FORK"]["read_p95_ms"] is None
    assert rows["uname"]["alignment_slack_ms"] == 1
    assert rows["bootstrap_1"]["read_union_ms"] == 1


def test_legacy_counters_are_unknown_and_lost_records_fail(tmp_path):
    receipt(tmp_path, [["START", 0, 10]])
    row = summarize(tmp_path)[0]
    assert not row["parse_audited"] and row["missing_insert"] is None
    receipt(tmp_path, [], "entries-in-buffer/entries-written: 15/16")
    with pytest.raises(ValueError, match="lost"):
        summarize(tmp_path)


def test_trace_duration_only_and_unmatched_io():
    trace_rows = import_module("improvements.standard-kvm.tests.cold_disk").trace_rows
    raw = """# entries-in-buffer/entries-written: 4/4
worker-1 [010] 1.000000: block_rq_insert: 8,16 R 4096 () 98765 + 8 0,0,0 [worker]
worker-1 [010] 1.001000: block_rq_issue: 8,16 R 4096 () 98765 + 8 0,0,0 [worker]
worker-1 [010] 1.003000: block_rq_complete: 8,16 R () 98765 + 8 0,0,0 [0]
worker-1 [010] 1.004000: block_rq_complete: 8,16 R () 98765 + 8 0,0,0 [0]
"""
    info, counters, requests = trace_rows(raw, 1_000_000_000)
    assert counters == {"no_issue": 1, "unfinished": 0}
    assert "worker" not in info and "98765" not in info
    assert len(requests) == 1 and requests[0][1:3] == ["R", 4096]
    start, _, _, wait, service = requests[0]
    assert (start, wait, service) == pytest.approx((1, 1, 2), abs=0.000002)
    with pytest.raises(ValueError, match="lost disk"):
        trace_rows(raw.replace("4/4", "4/5"), 0)
