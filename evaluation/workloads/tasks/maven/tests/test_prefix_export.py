"""Admission of a controlled tree must preserve the original three-graph sampling gate."""
import asyncio
from contextlib import nullcontext
import csv
import json
import shutil

import pytest

from evaluation.workloads import isolation
from evaluation.workloads.common.sampling import flash
from evaluation.workloads.tasks.maven import maven_prefix
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.common.graphs.rollout_inventory import (
    FLASH_REGISTRATION,
    approved,
    check_registration,
    control_receipt,
    register,
    registration,
)
from evaluation.workloads.runner.engine import Engine, graph_id
from evaluation.workloads.runner.events import canonical, identity
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.run import API_KEYS, approved_rollout, read_graph
from evaluation.workloads.common.graphs.suffix import leaves, single
from evaluation.workloads.tests.epcc_fixtures import mock_epcc
from evaluation.workloads.tests.fixtures import Playback
from evaluation.workloads.common.sampling import provenance
from evaluation.workloads.common.sampling import collect
from evaluation.workloads.common.graphs import sampling
from evaluation.workloads.tasks.maven.prefix_export import export
from evaluation.workloads.tests.sampling.batch import submit_batch


RESULT = identity("verified check receipt")


def _trace(base):
    """Reconstruct eight successful tool streams with the VM fixture's own suffix feedback."""
    source = read_graph(approved(base)[0])
    raw = sampling.read(base / "upstream/sample/maven-rollout-tvcache/trajectory.json")
    trace = maven_prefix.trace_header(source)
    plan = maven_prefix.plan(source)
    success = dict(exit_code=0, signal=None, timed_out=False, stdout="", stderr="", stdout_truncated=False,
                   stderr_truncated=False, subshell=False, shell_state_id="a"*64)
    paths = []
    for p in sampling.segments(raw):
        ops = [o for o in p["ops"] if o["kind"] != "WAIT"]
        actions = [("TOOL", success)] * 3 + [(o["kind"], o["feedback"]) for o in ops[1:]]
        steps = [dict(kind=kind, command=cmd, timeout=900, stdin="", feedback=view, expected=identity(view))
                 for cmd, (kind, view) in zip(plan[p["id"]], actions, strict=True)]
        paths.append(dict(id=p["id"], parent=None, save=None, ops=steps))
    trace["waves"] = [dict(paths=part, release=[]) for part in (paths[:4], paths[4:])]
    trace["digest"] = graph_id(trace)
    return trace


@pytest.fixture
def batch(tmp_path, monkeypatch):
    for key in API_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(isolation, "require_offline", lambda: None)
    monkeypatch.setattr(collect, "sampling_lease", nullcontext)
    monkeypatch.setattr(sampling, "physical_paths", lambda *args: None)
    provenance.load_asb_runtime()
    import zero_residency
    monkeypatch.setattr(zero_residency, "audit_zero_residency", lambda *args: None)
    base = tmp_path / "original"
    base.mkdir()
    # Recreate the historical eight-path source offline, including its original order.
    rows = registration(pilot="maven", batch_id="a" * 32, schedule=flash.MAVEN_SCHEDULE)
    (base / FLASH_REGISTRATION).write_bytes(canonical(rows) + b"\n")
    starts = iter(f"ls -1 dir{i}" for i in range(8))
    def choose(data):
        history = data["history"]
        if not history and (start := next(starts, None)):
            return "inspect", start
        if len(history) == 1:
            root = "/opt/" + history[0]["command"].split()[-1].replace("dir3", "dir2")
            return "prepare", (f"mkdir -p {root} /root/.m2 && "
                               f"tar -xf /opt/offline-cache/java-17.0.0-zulu.tar -C {root} && "
                               f"tar -xf /opt/offline-cache/m2-repo.tar -C /root/.m2 && "
                               f"{root}/17.0.0-zulu/bin/java -version")
        if len(history) == 2:
            directory = history[0]["command"].split()[-1]
            modules = ("log4j-api-java9,log4j-api,log4j-core-java9,log4j-core"
                       if directory in ("dir0", "dir1", "dir4") else "log4j-api,log4j-core")
            return "attempt", f"mvn -o -pl {modules} -am package -Dfixture={directory}"
        return "submit", None
    mock_epcc(monkeypatch, choose, native=True)
    async def sessions():
        probe = flash.client(base / "flash/probe.jsonl", "probe", RequestQueue(base / "queue"),
                             key="fixture-secret", native=True)
        await probe.decide(flash.NATIVE_PROBE, "probe")
        for entry in check_registration(base):
            await submit_batch(base, entry, epcc=True)
    asyncio.run(sessions())
    collect.offline(base, None)
    return base


def test_prefix_export_keeps_original_receipts_and_accepts_only_its_own_solos(batch):
    source = approved(batch)
    trace = _trace(batch)
    before = {p: p.read_bytes() for p in batch.rglob("*") if p.is_file()}
    target = export(batch, trace, RESULT)
    assert target == batch / "controlled" == export(batch, trace, RESULT)
    assert all(p.read_bytes() == data for p, data in before.items())
    assert {p.name for p in target.iterdir()} == {"audit", "frozen"}
    for file in ("audit/manifest.csv", "frozen/maven.input.json", *("frozen/" + p.name for p in source[1:])):
        assert (target / file).read_bytes() == (batch / file).read_bytes()
    with pytest.raises(ValueError, match="changed Maven prefix export"):
        export(batch, trace, identity("another result"))
    replay = batch.parent / "standalone"
    shutil.copytree(target, replay)
    inventory = approved(replay, scope="maven")
    tv = inventory[0]
    graph = read_graph(tv)
    assert maven_prefix.original(graph) == read_graph(source[0])
    assert approved_rollout(tv, graph) == inventory
    control = json.loads((replay / "audit/control.json").read_bytes())
    assert control["profile"] == "maven-module-tree-v5"
    assert control["logical_tools"] == 40 and control["replay_tools"] == 25
    assert control["saves"] == 4 and control["forks"] == 11
    assert control["solo_paths"] == 2 and control["leaves"] == leaves(graph)
    assert control["frontier"] == [1, 2, 7, 2]
    assert [(r["depth"], r["paths"], r["children"]) for r in control["branch_depths"]] == [
        (1, 8, 2), (2, 3, 3), (2, 5, 4), (4, 2, 2)]
    root, modules, jdks, suffixes = graph["waves"]
    assert root["paths"][0]["traces"] == [f"t{i}" for i in range(8)]
    assert [p["traces"] for p in modules["paths"]] == [["t0", "t1", "t4"], ["t2", "t3", "t5", "t6", "t7"]]
    assert [p["traces"] for p in jdks["paths"] if p["save"]] == [["t2", "t3"]]
    assert [p["traces"] for p in suffixes["paths"]] == [["t2"], ["t3"]]
    for previous, wave in zip(graph["waves"], graph["waves"][1:]):
        assert wave["release"] == [p["save"] for p in previous["paths"] if p["save"]]
    (replay / "solo").mkdir()
    projections = []
    for leaf in leaves(graph):
        solo = replay / "solo" / f"{tv.stem}-solo-{leaf}.json"
        solo.write_bytes(canonical(single(graph, leaf)))
        projection = read_graph(solo)
        assert approved_rollout(solo, projection) == inventory
        assert len(projection["waves"]) == 4
        with pytest.raises(ValueError, match="foreign solo"):
            approved_rollout(solo, dict(projection, source=read_graph(source[0])))
        projections.append(projection)
    for frozen in (graph, *projections):
        playback = Playback(frozen)
        asyncio.run(Engine.playback(playback))
        verify_events(frozen, dict(events=playback.events))
        assert all(e["kind"] != "WAIT" for e in playback.events)
    with pytest.raises(ValueError, match="wrong rollout scope"):
        approved(replay, scope="full")
    with pytest.raises(ValueError):
        register(replay, pilot="maven")


def test_control_must_match_both_original_and_executed_trees(batch):
    target = export(batch, _trace(batch), RESULT)
    tv = approved(target)[0]
    graph = read_graph(tv)
    marker, manifest = target / "audit/control.json", target / "audit/manifest.csv"
    original = marker.read_bytes()
    marker.unlink()
    with pytest.raises(ValueError, match="unpaired"):
        approved(target)
    marker.write_bytes(original.replace(RESULT.encode(), b"e"*64))
    with pytest.raises(ValueError, match="unverified Maven prefix"):
        approved(target)
    marker.write_bytes(original)
    tv.write_bytes((batch / "frozen" / tv.name).read_bytes())
    with pytest.raises(ValueError, match="unpaired"):
        approved(target)
    tv.write_bytes(canonical(graph) + b"\n")
    with manifest.open() as stream:
        rows = list(csv.DictReader(stream))
    # Even a fresh sidecar cannot bind the original inference ledger to the new VM tree.
    rows[0]["replay_paths"] = "12"
    with manifest.open("w", newline="") as stream:
        sampling._write_rows(stream, rows)
    with pytest.raises(ValueError, match="unverified Maven prefix"):
        approved(target)
    marker.write_bytes(canonical(control_receipt(graph, manifest.read_bytes())) + b"\n")
    with pytest.raises(ValueError, match="sample summary"):
        approved(target)


def test_export_reverifies_private_inputs_before_publication(batch):
    trace = _trace(batch)
    result = batch / "upstream/sample/maven-rollout-patr/result.json"
    result.write_bytes(result.read_bytes() + b"\n")
    assert len(approved(batch)) == 3
    with pytest.raises(ValueError, match="manifest differs"):
        export(batch, trace, RESULT)
    assert not (batch / "controlled").exists()
