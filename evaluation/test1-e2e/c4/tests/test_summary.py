"""A failed TOOL may have a reply even when the trajectory ends at WAIT."""
from importlib import import_module

import pytest

from evaluation.workloads.tasks.c4.frontier import empty_evidence

summary = import_module("evaluation.test1-e2e.c4.scripts.summarize")


def test_count_timeout_without_inventing_a_submission_or_verdict():
    branch = "g0p2"
    action = dict(branch=branch, command="fixture", event="e1")
    sent = [dict(action, kind="TOOL")]
    reply = dict(action, actual=dict(exit_code=124, timed_out=True, c4_frontier=empty_evidence()))
    graph = dict(strategy="rollout-patr", turns={branch: [dict(role="inspect")]}, scores={}, endings={})
    wave = dict(paths=[dict(id=branch, parent=None, save=None, ops=[dict(kind="WAIT")])])
    row, = summary.branches(graph, [wave], summary.paired_tools(sent, [reply]))
    assert (row["tools"], row["exit_codes"], row["timeouts"]) == (1, "124@1", 1)
    assert row["ending"] is None and row["passed"] is None
    for invalid in ([], [reply, reply], [dict(reply, branch="other")]):
        with pytest.raises(ValueError, match="feedback"):
            summary.paired_tools(sent, invalid)


def test_system_tables_stop_at_first_unverified_graph(tmp_path):
    system = tmp_path / "report"
    system.mkdir()
    graphs = [dict(graph="c4-rollout-" + name, digest=name) for name in ("bpo", "patr", "tvcache")]
    status = [dict(g, timing=state, diagnostics="excluded", solo_paths=0)
              for g, state in zip(graphs, ("verified", "incomplete", "pending"))]
    summary.dump(system / "status.csv", status)
    costs = [dict(graphs[0], variant=v, round="r1", solo=0) for v in "SDI"]
    summary.dump(system / "cost.csv", costs)
    summary.dump(system / "saves.csv", [dict(r, cut="trunk0") for r in costs])
    summary.dump(system / "effects.csv", [dict(graphs[0], baseline=v, round="r1") for v in "SD"])
    prefixes = [dict(graphs[0], saved=1)]
    summary.add_system(tmp_path, system, graphs, prefixes)
    assert len(summary.table(tmp_path / "status.csv")) == 3
    assert len(summary.table(tmp_path / "cost.csv")) == 3
    summary.dump(system / "cost.csv", costs + [dict(costs[0], **graphs[1])])
    with pytest.raises(ValueError, match="system graph"):
        summary.add_system(tmp_path, system, graphs, prefixes)
