import pytest

from improvements.rollouts.runtime.readiness.scripts.audit import METRICS, aggregates, compare, flagged, recheck_order
from improvements.rollouts.runtime.readiness.scripts.run import quiet, schedule
from evaluation.workloads.runner.policy import EXPLORE_CAPS


def test_pairs_balance_order_without_skipping_any_graph():
    first = schedule("r1")
    assert len(first) == 36
    assert schedule("r2") == first[::-1]
    assert set(first) == {(g, a) for g in EXPLORE_CAPS for a in "SC"}
    assert all(x[0] == y[0] and x[1] != y[1] for x, y in zip(first[::2], first[1::2]))
    assert sum(arm == "S" for _, arm in first[::2]) == 9


def test_quiet_uses_rates_and_requires_a_drained_queue():
    zero = dict(ns=0, sectors=0, queued=0, io=0, cpu=0, memory=0)
    after = dict(zero, ns=2_000_000_000, io=19_000, sectors=13000)
    assert quiet(zero, after)
    for edit in (dict(queued=1), dict(ns=1_000_000_000), dict(cpu=40001),
                 dict(sectors=16385), dict(memory=20001), dict(io=-1)):
        assert not quiet(zero, after | edit)


def runs():
    for rnd in ("r1", "r2"):
        for j, (graph, arm) in enumerate(schedule(rnd), 1):
            factor = 1.0 if arm == "S" else (0.9 if rnd == "r1" else 0.8)
            yield dict(round=rnd, graph=graph, arm="S" if arm == "S" else "I", position=j,
                       digest=graph, build="same", calls=12, saves=4, live=8, passed=8, ends=8,
                       **dict.fromkeys(METRICS, factor))


def test_order_does_not_flip_denominators_or_lose_the_smaller_saving():
    pairs, summary = compare(list(runs()))
    assert len(pairs) == 36 and len(summary) == 18
    assert all(v["min_peak_saved_pct"] == pytest.approx(10) for v in summary)
    assert all(v["peak_gib_pct"] == pytest.approx(-15) for v in summary)
    total = next(aggregates(pairs))
    assert total["pairs"] == total["peak_gib_lower"] == 36
    assert total["peak_gib_pct"] == pytest.approx(100 * ((.8 * .9)**.5 - 1))


def test_missing_replaced_or_mispaired_observations_fail_closed():
    rows = list(runs())
    for broken in (rows[:-1], rows + rows[:1], [dict(rows[0], digest="different"), *rows[1:]]):
        with pytest.raises(ValueError):
            compare(broken)


def test_recheck_keeps_primary_pairs_and_checks_thresholds_before_rounding():
    rows = list(runs())
    for r in rows:
        if r["arm"] == "I":
            r.update(peak_gib=.8, seconds=1.05)
    assert not list(flagged(rows))
    rows[0]["start_s"] = 3.1
    rows[2]["tool_mean_ms"] = 1.11
    labels = list(flagged(rows))
    assert labels == [dict(graph=rows[0]["graph"], triggers="start"),
                      dict(graph=rows[2]["graph"], triggers="tool_mean_ms")]
    assert recheck_order(labels, "verify2") == recheck_order(labels, "verify1")[::-1]
    for j in "12":
        swapped = [(g, "C" if a == "S" else "S") for g, a in recheck_order(labels, "verify" + j)]
        assert recheck_order(labels, "cross" + j) == swapped
    pairs, _ = compare(rows)
    assert next(aggregates(pairs))["wall_over_5"] == 0
