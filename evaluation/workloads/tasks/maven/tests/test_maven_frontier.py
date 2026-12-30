"""Exercise the registered Maven schedules against local HTTP and VM fixtures."""
import asyncio
from copy import deepcopy
import json

import pytest

from evaluation.workloads.common.sampling import flash
from evaluation.workloads.common.graphs.portable import portable
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.common.sampling.rollout import Rollout, audit_frontier, logical_paths
from evaluation.workloads.common.graphs.rollout_inventory import check_binding, registration
from evaluation.workloads.inputs import rollout_workload
from evaluation.workloads.runner.engine import Engine as Runner, graph_id
from evaluation.workloads.runner.events import identity
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.tests.epcc_fixtures import mock_epcc
from evaluation.workloads.tests.fixtures import Engine, Path, Playback, reject


def sample(tmp_path, monkeypatch, strategy, choose):
    engine = Engine("rollout-" + strategy)
    raw = engine.graph
    registered = registration(pilot="maven", batch_id="d" * 32, schedule=flash.MAVEN_SCHEDULE)
    label = raw["task"] + "-" + raw["strategy"]
    raw.update(input=rollout_workload("maven"), origin=flash.ORIGIN, schedule=flash.MAVEN_SCHEDULE, protocol=flash.PROTOCOL, native=True,
               registration_digest=identity(registered), shell_policy=flash.SHELL_POLICY)
    client = flash.client(tmp_path / (label + ".jsonl"), label, RequestQueue(tmp_path / "queue"),
                          key="fixture-secret", native=True)
    # The mock engine runs one path at a time. Inject the path ID solely in the fixture.
    decide = client.decide
    name = index = None
    mock_epcc(monkeypatch, lambda data: choose(name, int(index), data), native=True)
    async def decide_at(query, rid):
        nonlocal name, index
        name, index = rid.split("-")
        assert flash.MAVEN_NOTE in json.loads(query)["feedback_rules"]
        return await decide(query, rid)
    monkeypatch.setattr(client, "decide", decide_at)
    asyncio.run(Rollout(raw, client)(engine))
    raw["digest"] = graph_id(raw)
    check_binding(raw, registered)
    graph = portable(raw)
    check_binding(graph, registered)
    runner = Playback(graph)
    asyncio.run(Runner.playback(runner))
    verify_events(graph, dict(events=runner.events))
    return raw, graph


def test_prefixes_stay_on_their_pilot_and_stop_on_changed_feedback(tmp_path, monkeypatch):
    execute = Path.exec
    async def changed(path, command, kind="TOOL"):
        result = await execute(path, command, kind)
        if path.name == "t4" and command == "pwd":
            result["stdout"] = "different"
            path.path["ops"][-1]["expected"] = identity(result)
        return result
    monkeypatch.setattr(Path, "exec", changed)
    def choose(name, n, data):
        if name in ("t0", "t1"):
            assert "optional_next_command" not in data
            return [("inspect", "pwd" if name == "t0" else "ls -1"), ("prepare", "export JAVA_HOME=/jdk"),
                    ("attempt", "mvn -o compile >/tmp/build.log 2>&1"),
                    ("inspect", "cat /tmp/build.log"), ("submit", None)][n-1]
        return ("adopt", None) if "optional_next_command" in data else ("submit", None)
    raw, graph = sample(tmp_path, monkeypatch, "tvcache", choose)
    assert graph["assignments"] == {f"t{i+2}": dict(origin=f"t{i//3}", length=length)
                                    for i, length in enumerate((2, 3, 3, 2, 3, 3))}
    assert [sum(t["adopt"] for t in graph["turns"][f"t{i}"]) for i in range(8)] == [0, 0, 2, 3, 1, 2, 3, 3]
    assert len(logical_paths(graph)) == 8 and len(graph["waves"][0]["paths"]) == 3
    for g in (raw, graph):
        g["assignments"]["t2"]["origin"] = "t1"
        reject(g)


def fail_build(monkeypatch):
    execute = Path.exec
    async def failed(path, command, kind="TOOL"):
        result = await execute(path, command, kind)
        if command == "mvn -o package":
            result.update(exit_code=1, stdout="[INFO] BUILD FAILURE\n")
            path.path["ops"][-1]["expected"] = identity(result)
        return result
    monkeypatch.setattr(Path, "exec", failed)


def test_bpo_defers_all_siblings_and_reconstructs_their_own_histories(tmp_path, monkeypatch):
    fail_build(monkeypatch)
    trunk = ["export JAVA_HOME=/jdk", "mvn -o package", "mvn -o compile", "bash smoke.sh INFO id"]
    def choose(name, n, data):
        if name.startswith("trunk"):
            i = int(name[-1])
            if n == 1:
                return ("prepare" if not i else "attempt"), trunk[i]
        elif n == 1:
            assert [t["command"] for t in data["history"]] == trunk[:int(name[1])+1]
            return "inspect", "pwd"
        return "submit", None
    raw, graph = sample(tmp_path, monkeypatch, "bpo", choose)
    assert [len(w["paths"]) for w in graph["waves"]] == [1, 1, 1, 1, 6]
    assert [c["reason"] for c in graph["candidates"]] == ["setup", "build", "build-ok"]
    assert graph["waves"][-1]["release"] == graph["selected"] == ["trunk0", "trunk1", "trunk2"]
    assert len(graph["scores"]) == 7
    audit_frontier(dict(raw, waves=raw["waves"][:-1]), partial=True)
    for g in (raw, graph):
        bad = deepcopy(g)
        bad["selected"].pop()
        reject(bad)
        g["waves"][-1]["paths"][0]["parent"] = "trunk2"
        reject(g)


def test_unneeded_final_candidate_is_released_at_submission(tmp_path, monkeypatch):
    def choose(name, n, data):
        return ("attempt", "mvn -o compile") if name == "trunk0" else ("submit", None)
    _, graph = sample(tmp_path, monkeypatch, "bpo", choose)
    assert graph["candidates"] == [dict(parent="trunk0", reason="build-ok")]
    assert not graph["selected"] and graph["waves"][-1]["release"] == ["trunk0"]
    assert len(graph["waves"]) == 2 and len(graph["scores"]) == 1


def test_patr_single_winner_no_intermediate_checker(tmp_path, monkeypatch):
    fail_build(monkeypatch)
    def choose(name, n, data):
        assert n == 1 and all("progress" not in item for item in data["history"])
        if name.startswith("g0"):
            return "prepare", "export JAVA_HOME=/jdk"
        if name.startswith("g1"):
            return "attempt", "mvn -o package" if name == "g1p0" else "mvn -o compile"
        if name.startswith("g2"):
            assert data["history"][-1]["command"] == "mvn -o compile"
            return "attempt", "bash smoke.sh DEBUG id"
        return "submit", None
    raw, graph = sample(tmp_path, monkeypatch, "patr", choose)
    assert [row["parent"] for row in graph["winners"]] == ["g0p0", "g1p1", "g2p0"]
    assert sum(v == "prune" for v in graph["endings"].values()) == 9
    assert len(graph["scores"]) == 13 and "progress" not in graph
    assert sum(p["parent"] is not None for p in logical_paths(graph)) == 12
    assert not any(o["kind"] == "SCORE" for p in logical_paths(graph) for o in p["ops"])
    audit_frontier(dict(raw, waves=raw["waves"][:-1]), partial=True)
    for g in (raw, graph):
        bad = deepcopy(g)
        ops = bad["waves"][1]["paths"][0]["ops"]
        next(op for op in ops if op["kind"] == "TOOL")["kind"] = "SCORE"
        reject(bad)
        g["winners"][1]["parent"] = "g1p0"
        reject(g)


@pytest.mark.parametrize("strategy,terminals", [("patr", 4), ("bpo", 1), ("tvcache", 8)])
def test_immediate_submit_preserves_zero_sharing(tmp_path, monkeypatch, strategy, terminals):
    raw, graph = sample(tmp_path, monkeypatch, strategy, lambda *args: ("submit", None))
    assert len(graph["scores"]) == terminals
    assert not any(p["save"] for p in logical_paths(raw))
    assert all(e == "submitted" for e in graph["endings"].values())
