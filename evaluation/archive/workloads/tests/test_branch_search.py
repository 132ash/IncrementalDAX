"""Regression tests for policy semantics, independently of graph signatures."""
from copy import deepcopy
import json

import pytest

from evaluation.workloads.common.sampling import agent_provider
from evaluation.archive.workloads import branching
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.policy import BRANCH_DIR
from evaluation.workloads.runner.run import read_graph


def sample(name):
    return read_graph(BRANCH_DIR / f"c4-branch-{name}.json")


def reject(graph):
    graph["digest"] = graph_id(graph)
    with pytest.raises(ValueError):
        validate(graph)


def test_backbone_precedes_six_complete_continuations():
    graph = sample("bpo")
    assert [len(w["paths"]) for w in graph["waves"]] == [1, 1, 1, 1, 6]
    siblings = graph["waves"][-1]["paths"]
    assert [p["parent"] for p in siblings] == ["cut1", "cut1", "cut2", "cut2", "cut3", "cut3"]
    assert all(len(graph["turns"][p["id"]]) >= 2 for p in siblings)
    siblings[0]["parent"] = "cut2"
    reject(graph)


def test_process_score_rank_and_partial_tie():
    plan = branching.schedule("branch-patr")
    first = next(plan)
    scores = {name: [dict(score=k)] for (name, _, _), k in zip(first, [1, 8, 8, 0])}
    counts = branching.selection("branch-patr", 0, first, scores)
    assert counts == [1, 2, 1, 0]
    assert [j[1] for j in plan.send(counts)] == ["g0p0", "g0p1", "g0p1", "g0p2"]
    graph = sample("patr")
    graph["turns"]["g0p1"][-1]["score"] += 1
    reject(graph)


def test_offline_traces_must_link_to_independent_requests():
    graph = sample("tvcache")
    assert all(o["kind"] != "WAIT" for w in graph["waves"] for p in w["paths"] for o in p["ops"])
    assert graph["comparison"]
    assert all(len([t for t in path if "inference" in t]) == 5 for path in graph["turns"].values())
    methods = [(p[3]["arguments"]["family"], p[4]["arguments"]["family"])
               for p in graph["turns"].values()]
    assert len(set(methods)) == 8 and all(a != b for a, b in methods)
    a, b = (graph["turns"][t][3]["inference"] for t in ("t0", "t1"))
    a["provider_request_sha256"] = b["provider_request_sha256"]
    reject(graph)


def test_flash_checks_actual_response_and_cache_counts():
    request = agent_provider.BRANCH_MODEL
    _, body = agent_provider._payload(request, "test")
    assert body["thinking"]["type"] == "disabled"
    reply = dict(model=agent_provider.BRANCH_RESPONSE, id="fixture", usage=dict(
        prompt_tokens=120, completion_tokens=7, prompt_cache_hit_tokens=80, prompt_cache_miss_tokens=40),
        choices=[dict(finish_reason="stop", message=dict(content=json.dumps(dict(layout="flat"))))])
    args, meta = agent_provider._answer(reply, request)
    assert args == {"layout": "flat"} and meta["cost_usd"] == pytest.approx((40*.30+7*1.20+80*.006)/1e6)
    unknown = deepcopy(reply)
    unknown["model"] = "unrelated"
    with pytest.raises(ValueError):
        agent_provider._answer(unknown, request)
    reply["usage"]["prompt_cache_miss_tokens"] += 1
    with pytest.raises(ValueError):
        agent_provider._answer(reply, request)
