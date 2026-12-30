"""Window boundaries and counters that differ from the old full-monitor table."""
import pytest

from evaluation.workloads.runner.metrics import G
from evaluation.workloads.runner.waves import memory_window
from improvements.rollouts.runtime.readiness.scripts.measure import check_handoff, counters


def test_handoff_requires_observed_counters_and_keeps_partial_acknowledgments():
    s = dict(installed=0, incremental=0, discard_acked=0, journal_errors=0)
    i = dict(s, installed=9, incremental=9, discard_acked=8)
    check_handoff(s, False)
    check_handoff(i, True)
    for bad in (s, dict(i, journal_errors=None), dict(i, discard_acked=None),
                dict(i, journal_errors=1), dict(i, discard_acked=10)):
        with pytest.raises(ValueError):
            check_handoff(bad, True)


def window(peaks=(1, 3, 8, 8)):
    origin = 1_000_000_000
    rows = [dict(monotonic_ns=origin + offset * 1_000_000, boundary=boundary,
                 memory_current=current * G, memory_peak=peak * G, memory_stat={})
            for offset, boundary, current, peak in zip(
                (-100, 100, 300, 500), ("start", None, None, "end"), (1, 3, 5, 7), peaks)]
    return dict(rollout_start_monotonic_ns=origin, elapsed_ns=400_000_000, host_monitor_samples=4,
                memory_peak_bytes=8 * G, memory_gib_seconds=2.4), rows


def test_interpolate_both_edges_and_keep_kernel_peak():
    data = memory_window(*window())
    assert data["gib_s"] == pytest.approx(1.6)
    assert data["avg_gib"] == pytest.approx(4)
    assert data["monitor_gib_s"] == 2.4
    assert data["pre_ms"] == data["post_ms"] == 100
    assert data["max_sample_ms"] == 200
    assert data["peak_gib"] == 8 and data["sampled_peak_gib"] == 5
    assert (data["peak_lo_ms"], data["peak_hi_ms"], data["peak_ambiguous"]) == (100, 300, 0)


@pytest.mark.parametrize("peaks,lo,hi", [
    ((8, 8, 8, 8), None, -100),
    ((1, 8, 8, 8), -100, 100),
    ((1, 3, 5, 8), 300, 500),
])
def test_keep_and_flag_peaks_that_cannot_be_located_inside_graph(peaks, lo, hi):
    data = memory_window(*window(peaks))
    assert data["peak_gib"] == 8 and data["peak_ambiguous"] == 1
    assert (data["peak_lo_ms"], data["peak_hi_ms"]) == (lo, hi)


@pytest.mark.parametrize("change", [
    dict(elapsed_ns=600_000_000), dict(rollout_start_monotonic_ns=899_999_999),
    dict(memory_gib_seconds=1.6), dict(memory_peak_bytes=5 * G), dict(host_monitor_samples=5),
])
def test_reject_undercoverage_or_receipt_mismatch(change):
    receipt, rows = window()
    with pytest.raises(ValueError):
        memory_window(receipt | change, rows)


def test_monitor_endpoints_and_missing_psi():
    receipt = dict(io_delta={"rios": 2}, major_faults=4, host_total_cpu={"cgroup_usage_usec": 900})
    rows = [dict(io_stat={"rios": 5 + 2*i}, memory_stat={"pgmajfault": 2 + 4*i},
                 pressure_us={"io": {"some": 20 + 12*i}, "cpu": {"some": 40 + 18*i}})
            for i in (0, 1)]
    data = counters(receipt, rows)
    assert data["io_some_s"] == 12e-6 and data["cpu_some_s"] == 18e-6
    with pytest.raises(ValueError, match="monitor counters"):
        counters(receipt | {"io_delta": {"rios": 7}}, rows)
    del rows[-1]["pressure_us"]["io"]
    with pytest.raises(ValueError, match="pressure"):
        counters(receipt, rows)
