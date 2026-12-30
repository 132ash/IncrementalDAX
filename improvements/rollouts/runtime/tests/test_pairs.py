"""Reject mixing inputs or builds, including when the faster arm changes."""
import pytest

from improvements.rollouts.runtime.readiness.scripts import firstread


def test_require_matched_arms_and_keep_negative_results():
    rows = [dict(graph=label, ordinal=order, arm=arm, digest=label, build="current",
                 calls=12, saves=4, live=8, passed=8, ends=8, start_s=.5, seconds=1, peak_gib=1,
                 avg_gib=1, gib_s=1, child_ms=ms, tool_mean_ms=2)
            for label in firstread.EXPLORE_CAPS
            for order, arm, ms in [(1, "I", 3), (2, "S", 2)]]
    pairs = list(firstread.compare(rows))
    assert len(pairs) == 18 and all(p["first"] == "I" and p["reduction_pct_child_ms"] == -50
                                    for p in pairs)
    for invalid in (rows[:-1], rows + [rows[0]], rows[:-1] + [dict(rows[-1], digest="old")],
                    rows[:-1] + [dict(rows[-1], build="old")]):
        with pytest.raises(ValueError):
            list(firstread.compare(invalid))


def test_keep_c4_access_patterns_separate_and_enforce_reversed_order():
    rows = [dict(graph=label, batch=batch, ordinal=n, digest=label, arm="I",
                 build=firstread.PARENT if batch in ("parent", "reverse") else "new",
                 child_ms=20 if batch in ("parent", "repeat") else 10, seconds=1, incremental=1)
            for label in firstread.C4 for n, batch in enumerate(("cost", "parent", "reverse", "repeat"))]
    pairs = list(firstread.controls(rows))
    assert [x["child_reduction_pct"] for x in pairs] == [50, 50, -100, -100]
    for key, value in (("ordinal", 0), ("build", firstread.PARENT), ("arm", "S"), ("digest", "other")):
        with pytest.raises(ValueError):
            list(firstread.controls(rows[:-1] + [dict(rows[-1], **{key: value})]))
