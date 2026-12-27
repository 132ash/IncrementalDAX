"""Counterbalancing, failure retention and pair weighting without VM access."""
import json

import pytest

from improvements.branching.scripts import matrix


def test_subsets_keep_full_order_and_each_strategy_balances():
    strategies = matrix.STRATEGIES
    sample = ("c4", "retail", "django")
    first, second = (list(matrix.order(rnd, matrix.AGENT_TASKS, strategies)) for rnd in matrix.ROUNDS)
    assert len(first) == 2 * len(matrix.BRANCH_CAPS) == 48
    assert {(label, arm) for label, arm, _ in first} == {
        (label, arm) for label in matrix.BRANCH_CAPS for arm in "SC"}
    assert [(g, a, p) for g, a, p in first if g.split("-")[0] in sample] == list(
        matrix.order("r1", sample, strategies))
    assert [(g, "S" if a == "C" else "C", p) for g, a, p in first] == second
    for strategy in strategies:
        assert sum(g.endswith(strategy) and a == "S" and p == 1 for g, a, p in first) == 4


def test_missing_mismatched_or_repeated_receipts_are_not_pairs():
    runs = []
    labels = ["c4-branch-bpo"]
    for rnd in matrix.ROUNDS:
        for label, arm, pos in matrix.order(rnd, ["c4"], ["bpo"]):
            value = 2 if arm == "S" else (1 if rnd == "r1" else 8)
            runs.append(dict(round=rnd, graph=label, arm="S" if arm == "S" else "I", position=pos,
                             ordinal=len(runs)+1, result_sha256=rnd+arm, digest="d", build="b",
                             **dict.fromkeys(matrix.METRICS, value), **dict.fromkeys(matrix.COUNTS, 2)))
    compare = lambda data: matrix.compare(data, matrix.ROUNDS, labels)
    pairs, summary = compare(runs)
    assert [p["first"] for p in pairs] == ["S", "I"]
    assert all(r["pairs"] == 2 and r["tools_over_5"] == 1 for r in summary)
    assert summary[0]["seconds_pct"] == pytest.approx(100 * (2**.5 - 1))
    for change in (dict(tool_count=3), dict(ordinal=5), dict(build="a"), dict(digest="e"),
                   dict(result_sha256=runs[0]["result_sha256"])):
        with pytest.raises(ValueError):
            compare([*runs[:-1], runs[-1] | change])
    with pytest.raises(ValueError, match="incomplete"):
        compare(runs[:-1])


def test_resume_preserves_failed_start_excludes_cleanup_or_feedback_errors(tmp_path):
    label = "c4-branch-bpo"
    failures = []
    args = tmp_path, "r1", label, "C", failures
    base = matrix.attempt(*args)
    folder = base / "replay" / label / "C"
    folder.mkdir(parents=True)
    (base / "ready.json").write_text("{}")
    path = folder / "result.json"
    r = dict(status="FAIL", variant="C", backend=matrix.BRANCH_VARIANTS["C"],
             rollout_started=True, error="aenv start failed, private error",
             service_cleanup=dict(verified=True, credentials_removed=True))
    path.write_text(json.dumps(r))
    retry = matrix.attempt(*args)
    assert retry.name == base.name + "-retry01" and "private" not in repr(failures)
    assert len(failures) == 1 and failures[0]["arm"] == "I"
    for change in (dict(error="bad output"), dict(service_cleanup=dict(verified=True)), dict(events=[{}])):
        path.write_text(json.dumps(r | change))
        with pytest.raises(ValueError, match="inspect"):
            matrix.attempt(*args)
    path.write_text(json.dumps(dict(status="PASS")))
    assert matrix.attempt(*args) == base
    retry.mkdir()
    with pytest.raises(ValueError, match="repeated"):
        matrix.attempt(*args)


def test_missing_root_probe_requires_cumulative_child_coverage():
    cuts = [dict(root="a", parent=None), dict(root="b", parent="a"), dict(root="c", parent="a")]
    probes = [dict(root="b", errors=0), dict(root="c", errors=0)]
    detail = dict(journal_errors=None, discard_acked=None, installed=3, incremental=3)
    matrix.validate_handoff(cuts, probes, detail, True, allow_empty=False)
    for incomplete in (probes[:1], [probes[0], dict(probes[1], errors=1)]):
        with pytest.raises(ValueError, match="ancestor"):
            matrix.validate_handoff(cuts, incomplete, detail, True, allow_empty=False)
    with pytest.raises(ValueError, match="ancestor"):
        matrix.validate_handoff(cuts, probes, detail, False, allow_empty=False)
