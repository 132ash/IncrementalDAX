"""Keep verifier failures and sampling waits out of replay costs."""
from copy import deepcopy

import pytest

from improvements.rollouts.controlled.llm.scripts.provenance import behavioral, physical_paths, rollout, timing


def test_behavioral_failures_are_distinct_from_verifier_exit():
    tool = dict(feedback=dict(stdout='1 2 {"keep":true,"drop":false}\n', stdout_truncated=False))
    ops = dict(TOOL=tool, VERIFY=deepcopy(tool), SCORE=dict(feedback=dict(stdout="1")))
    assert behavioral("xarray", 0, ops) == dict(checks_passed=1, checks_total=2)
    ops["VERIFY"]["feedback"]["stdout"] = '1 2 {"keep":false,"drop":true}\n'
    with pytest.raises(ValueError, match="reproduce"):
        behavioral("xarray", 0, ops)


def test_strip_synthetic_wait_only_on_sampling_copy(monkeypatch):
    graph = dict(waves=[dict(paths=[dict(ops=[dict(kind="WAIT"), dict(kind="TOOL")])])])
    result = dict(events=[dict(kind="TOOL", index=1)])
    def audit(folder, frozen, receipt):
        assert frozen["waves"][0]["paths"][0]["ops"] == [dict(kind="TOOL")]
        assert receipt["events"] == [dict(kind="TOOL", index=0)]
    monkeypatch.setattr(rollout, "paths", audit)
    physical_paths(None, graph, result)
    assert len(graph["waves"][0]["paths"][0]["ops"]) == 2 and result["events"][0]["index"] == 1


def test_wait_and_prefix_time_must_match_live_sampling_window():
    p = dict(id="p", inference=dict(observed_wait_ns=7), cache_key="root", observed_cost_ns=3)
    graph = dict(waves=[dict(paths=[p])])
    result = dict(events=[dict(branch_id="p", kind="START", end_ns=10),
                          dict(branch_id="p", kind="TOOL", start_ns=17, elapsed_ns=3)])
    timing(graph, result)
    p["observed_cost_ns"] = 4
    with pytest.raises(ValueError, match="prefix"):
        timing(graph, result)
    p["inference"]["observed_wait_ns"] = 8
    with pytest.raises(ValueError, match="inference"):
        timing(graph, result)
