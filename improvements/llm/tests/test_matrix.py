from collections import Counter
import pytest
from evaluation.workloads.runner.policy import AGENT_CAPS
from improvements.llm.scripts.matrix import phase_rows, schedule
from improvements.readiness.scripts.measure import check_handoff


def test_controls_keep_empty_handoffs_but_still_require_observed_counters():
    row = dict(journal_errors=0, discard_acked=0, installed=0, incremental=0)
    check_handoff(row, True, allow_empty=True)
    with pytest.raises(ValueError):
        check_handoff(row, True)
    for bad in (dict(row, discard_acked=None), dict(row, installed=1), dict(row, journal_errors=1)):
        with pytest.raises(ValueError):
            check_handoff(bad, True, allow_empty=True)
    with pytest.raises(ValueError):
        check_handoff(dict(row, installed=1, incremental=1), False, allow_empty=True)


def test_balanced_schedule_matches_position_and_reverses_arms():
    first, second = schedule("r1"), schedule("r2")
    assert len(first) == 48
    assert set(first) == {(g, k) for g in AGENT_CAPS for k in "SC"}
    assert all(first[i][0] == first[i+1][0] for i in range(0, len(first), 2))
    assert Counter(k for _, k in first[::2]) == {"S": 12, "C": 12}
    assert second == [(g, "S" if k == "C" else "C") for g, k in first]
    with pytest.raises(ValueError):
        schedule("r3")


def test_rapid_source_inspection_is_retained_with_unknown_pressure(tmp_path):
    e = dict(kind="TOOL", branch_id="cut1", start_ns=10, end_ns=60, elapsed_ns=50)
    r = dict(events=[e], rollout_start_monotonic_ns=100)
    rows = list(phase_rows(tmp_path, r, [dict(monotonic_ns=n) for n in (108, 121, 160)], {}))
    assert rows == [dict(phase="cut1", seconds=50e-9, points=1)]
