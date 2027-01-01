"""One terminal observation per branch and half-open group sampling windows."""
import pytest

from evaluation.workloads.common.replay.asi_memory import counters, mapped_growth


def test_half_open_and_short_windows():
    stamps, file_mapped = [1, 2, 5, 8], [20, 30, 10, 200]
    assert mapped_growth(stamps, file_mapped, dict(start_ns=2, end_ns=8)) == -20
    assert mapped_growth(stamps, file_mapped, dict(start_ns=3, end_ns=8)) is None


def test_guest_counters_preserve_branches():
    def event(i):
        return dict(kind='VERIFY', branch_id=str(i), guest_capabilities=dict(
            damon_enabled='Y', kdamond_pid=42, damon_actual={}, damon_expected={},
            damon_counters={'bytes_reclaimed_regions': 10+i}))
    events = [event(i) for i in range(5)]
    assert max(counters(events).values()) == 14
    for broken in [events[:-1], [*events, event(4)]]:
        with pytest.raises(ValueError):
            counters(broken)
