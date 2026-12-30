"""Only the monitor interval common to all publishing branches is attributable."""
import pytest

from improvements.rollouts.controlled.gpt.scripts.patr import overlap


def test_overlap_uses_internal_samples_and_distinguishes_missing_coverage():
    samples = [dict(monotonic_ns=t*1_000_000, pressure_us=dict(io=dict(full=t*500), cpu=dict(some=t*2)),
                    cpu=dict(cgroup=dict(usage_usec=t*3000))) for t in range(100, 161, 10)]
    def event(a, b):
        return dict(start_ns=a*1_000_000, end_ns=b*1_000_000)

    def clipped(last):
        return overlap([event(2, last), event(15, 58), event(10, 60), event(0, 65)], samples, 100_000_000)

    assert clipped(42) == dict(overlap_ms=27, samples=3, covered_ms=20, io_full_ms=10,
                               cpu_some_ms=.04, cpu_ms=60)
    assert clipped(14)["overlap_ms"] == 0
    assert clipped(22)["io_full_ms"] is None
    samples[4]["pressure_us"]["io"]["full"] = 0
    with pytest.raises(ValueError, match="counter"):
        clipped(42)
