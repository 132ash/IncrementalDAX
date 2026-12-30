"""Counterbalancing, failure retention and pair weighting without VM access."""
import json

import pytest

from improvements.rollouts.controlled.branching.scripts import matrix
from evaluation.setup.experiment import readiness as runner


@pytest.mark.parametrize("gpt", [False, True])
def test_inventory_and_replay_resolve_the_same_catalog(tmp_path, monkeypatch, gpt):
    label = "c4-branch-bpo"
    directory = matrix.BRANCH_GPT_DIR if gpt else matrix.BRANCH_DIR
    flags = dict(build=matrix.STREAM_BUILD, base=True, firstread=True, indexed=True, stream=True)
    (tmp_path / "manifest.json").write_text(json.dumps(dict(build_id="test", standard_kvm=flags)))

    def inventory(root, caps, *, model):
        assert root == directory and caps == matrix.BRANCH_CAPS
        assert model == (matrix.DEFAULT_MODEL if gpt else matrix.BRANCH_MODEL)
        return {label: dict(digest="sample")}

    def seed(base, caps, *, expected_build, graph_paths, arms):
        assert arms == "SC"
        assert graph_paths == ({label: directory / (label + ".json")} if gpt else None)
        return "test", []

    def capture(cmd, *, check):
        if cmd[1] == "repeat":
            cmd[-1].mkdir()
            return
        assert cmd[4] == "replay" and cmd[6] == (directory / (label + ".json") if gpt else label)
        assert cmd[7:] == ["S", "--wait", "zero", "--cap", "12"]
        raise RuntimeError("captured replay")

    monkeypatch.setattr(matrix, "check_inputs", inventory)
    monkeypatch.setattr(matrix, "build_identity", lambda manifest: "test")
    monkeypatch.setattr(runner, "seed_info", seed)
    monkeypatch.setattr(runner, "settle", lambda *_: [])
    monkeypatch.setattr(runner.subprocess, "run", capture)
    with pytest.raises(RuntimeError, match="captured replay"):
        matrix.matrix(tmp_path, ["r1"], ["c4"], ["bpo"], run=True, branch_gpt=gpt)


def test_custom_replay_cannot_fall_back_to_a_shared_label(tmp_path):
    label = "c4-branch-bpo"
    for paths in ({}, {label: matrix.BRANCH_GPT_DIR / "other.json"}):
        with pytest.raises(ValueError, match="replay graph path"):
            runner.execute(tmp_path, "r1", [(label, "S")], caps=matrix.BRANCH_CAPS, graph_paths=paths)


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
    with pytest.raises(ValueError, match="changed between rounds"):
        compare([dict(r, digest=r["round"]) for r in runs])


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
    path.write_text(json.dumps(dict(status="PASS", graph_id="other")))
    with pytest.raises(ValueError, match="another graph"):
        matrix.attempt(*args, digest="expected")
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
