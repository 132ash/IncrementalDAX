"""Check interpolation, clipping and overlapping launches without VM receipts."""
import pytest

from evaluation.workloads.runner.waves import curve, memory_bins, split_task


def sample(seconds, gib):
    return dict(monotonic_ns=seconds*10**9, memory_current=gib*2**30,
                memory_stat=dict(anon=gib*2**29, file=gib*2**29, kernel=0))


def test_interpolation_across_empty_wave_and_final_boundary():
    spans = memory_bins([sample(0, 1), sample(4, 5), sample(5, 5)], 10**9, [0, 2*10**9, 3*10**9])
    assert [x["samples"] for x in spans] == [1, 0, 0, 2]
    assert [x["gib_s"] for x in spans] == pytest.approx([1.5, 6, 4.5, 5])
    assert "peak_B" not in spans[1]
    assert spans[-1]["anon_B"] == 5*2**29


def test_partial_coverage_is_never_extended():
    spans = memory_bins([sample(2, 3), sample(3, 5)], 0, [10**9, 4*10**9])
    assert [x["covered_ns"] for x in spans] == [0, 10**9, 0]
    assert spans[1]["gib_s"] == 4
    with pytest.raises(ValueError, match="non-monotonic"):
        memory_bins([sample(2, 1), sample(1, 1)], 0, [0])


def test_curve_clips_at_replay_boundaries_and_uses_current():
    series = [sample(0, 1), sample(2, 5), sample(4, 3)]
    for entry, scans in zip(series, [0, 2, 6]):
        entry["memory_peak"] = 5 * 2**30
        entry["memory_stat"]["pgscan"] = scans
    assert curve(series, 10**9, 2*10**9) == ([0, 1, 2], [3, 5, 4], [1])
    assert curve(series, 0, 4*10**9) == ([0, 2, 4], [1, 5, 3], [2, 4])
    with pytest.raises(ValueError, match="cover replay"):
        curve(series, 0, 5*10**9)


def test_split_task_counts_launch_span_once():
    wave = dict(start_span_ms="", fork_span_ms="0.001234", task_ns="3000")
    assert split_task(wave) == dict(start=0, fork=1234, after_launch=1766)
    with pytest.raises(ValueError, match="one launch type"):
        split_task(dict(wave, start_span_ms="0.0001"))
    with pytest.raises(ValueError, match="outside task"):
        split_task(dict(wave, task_ns="1233"))
