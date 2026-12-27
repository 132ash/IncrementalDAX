"""Check the boundaries used for the five-system main table without a VM."""
from copy import deepcopy
import csv
import json

import pytest

from evaluation.workloads.runner import main_report
from evaluation.workloads.runner.main_report import G, event_metrics, memory


def series():
    # Graph occupies seconds [1,4). Total memory peaks at t=2, cached file
    # memory at t=3. Both largest outside-window samples must be excluded.
    points = [(8, 8, 2), (6, 2, 1), (5, 4, 1), (7, 5, 1)]
    samples = [dict(monotonic_ns=t*10**9, memory_peak=8*G, memory_current=x*G,
                    boundary=boundary, memory_stat=dict(file=f*G, shmem=s*G))
               for (x, f, s), t, boundary in zip(points, (0, 2, 3, 5), ("start", "", "", "end"))]
    r = dict(rollout_start_monotonic_ns=10**9, elapsed_ns=3*10**9,
             memory_peak_bytes=8*G, memory_gib_seconds=31.5, host_monitor_samples=4)
    return r, samples


def test_cache_is_clipped_independently_of_total_memory():
    r, samples = series()
    row = memory(r, samples)
    assert row["peak_ambiguous"] and row["sampled_file_gib"] == 2
    assert row["page_cache_sampled_peak_gib"] == 3
    assert row["page_cache_gib_s"] == 7.5 and row["page_cache_avg_gib"] == 2.5
    assert row["page_cache_gib_s"] == row["file_gib_s"] - row["shmem_gib_s"]
    assert row["gib_s"] == 17.5
    del samples[0]["memory_stat"]["shmem"]
    row = memory(r, samples)
    assert not row["page_cache_available"] and row["page_cache_avg_gib"] is None
    r["elapsed_ns"] = 5*10**9
    with pytest.raises(ValueError, match="coverage"):
        memory(r, samples)


def test_snapshot_and_restore_keep_their_own_intervals():
    graph = dict(waves=[dict(paths=[dict(id=b, parent=parent, save=not parent, ops=[dict(kind="TOOL")])])
                        for b, parent in (("cut0", None), ("s0p0", "cut0"))])

    def event(branch, kind, start, end, **extra):
        return dict(branch_id=branch, kind=kind, start_ns=start, end_ns=end, elapsed_ns=end-start, **extra)

    r = dict(elapsed_ns=102, events=[
        event("cut0", "START", 0, 5), event("cut0", "TOOL", 5, 15),
        event("cut0", "SNAPSHOT", 15, 45, create_ns=22), event("cut0", "RETIRE", 45, 56, exit_ns=9),
        event("s0p0", "FORK", 56, 76, parent_branch_id="cut0"),
        event("s0p0", "TOOL", 76, 99, restore_to_first_ns=42), event("s0p0", "RETIRE", 99, 102)])
    row, detail = event_metrics(r, graph)
    assert row["checkpoint_mean_ms"] == 30/1e6 and row["create_mean_ms"] == 22/1e6
    assert row["restore_mean_ms"] == 20/1e6 and row["first_mean_ms"] == 42/1e6
    assert row["tool_count"] == 2 and row["tool_p95_ms"] == 23/1e6 and len(detail) == 7
    invalid = deepcopy(r)
    invalid["events"][4]["parent_branch_id"] = "s0p0"
    with pytest.raises(ValueError, match="restore parent"):
        event_metrics(invalid, graph)
    r["events"].pop()
    with pytest.raises(ValueError, match="incomplete"):
        event_metrics(r, graph)


def test_failed_idax_counts_as_i_without_exporting_raw_errors(tmp_path, monkeypatch):
    folder = tmp_path / "replay" / "hf-agent-bpo" / "C"
    folder.mkdir(parents=True)
    (tmp_path / "target.json").write_text("{}")
    failure = dict(status="FAIL", variant="C", backend=main_report.BRANCH_VARIANTS["C"], error="sensitive")
    (folder / "result.json").write_text(json.dumps(failure))
    monkeypatch.setattr(main_report, "check_inputs", lambda *args: {"hf-agent-bpo": {}})
    main_report.report(tmp_path / "report", [tmp_path])
    path = tmp_path / "report/failures.csv"
    row, = csv.DictReader(path.read_text().splitlines())
    assert row["arm"] == "I" and row["cleanup_verified"] == "False" and "sensitive" not in path.read_text()
    assert not (tmp_path / "report/runs.csv").exists()
    with pytest.raises(ValueError, match="duplicate"):
        main_report.report(tmp_path / "duplicate", [tmp_path, tmp_path])


def test_verified_flag_alone_does_not_rule_out_a_leak():
    cleanup = dict(verified=True, credentials_removed=True, mounts=[], source_fds=[])
    assert main_report.cleanup_verified(dict(service_cleanup=cleanup))
    for change in (dict(source_fds=[1]), dict(mounts=["busy"]), dict(credentials_removed=False), dict(forced_stop=True)):
        assert not main_report.cleanup_verified(dict(service_cleanup=cleanup | change))
