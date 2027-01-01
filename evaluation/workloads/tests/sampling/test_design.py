"""Manual boundaries must survive private billing, frozen audit and clean replay admission."""
import asyncio
from contextlib import nullcontext
from copy import deepcopy
import json
import shutil

import pytest

from evaluation.workloads import isolation
from evaluation.workloads.common.graphs import sampling, shared_tree
from evaluation.workloads.common.graphs.rollout_inventory import check_registration, register
from evaluation.workloads.common.replay import bpo as comparison, suite
from evaluation.workloads.common.sampling import collect, derived, design, flash, provenance, shared, shared_frontier
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.runner.events import identity
from evaluation.workloads.tasks.c4.frontier import empty_evidence
from evaluation.workloads.tests.epcc_fixtures import mock_epcc
from evaluation.workloads.tests.fixtures import Path
from evaluation.workloads.tests.sampling.batch import submit_batch


@pytest.mark.parametrize("scope", ["c4", "maven-bpo", "xarrayclean-bpo",
                                    derived.PYTEST_SCOPE, "pdf-bpo", "cython-bpo", "fasttext-bpo",
                                    derived.FIT_SCOPE, "fasttext-derived-bpo", "retained-prefix"])
def test_designed_batch(tmp_path, monkeypatch, scope):
    retained = scope == "retained-prefix"
    if retained:
        scope = derived.PYTEST_SCOPE
    base = tmp_path / "private"
    base.mkdir()
    if scope in derived.SCOPES:
        commands = ["pwd", "find input", "python3 write.py", "python3 run.py", "python3 read.py"]
        tools = [dict(kind="TOOL", role="attempt", command=c, expected=identity(c), status=0) for c in commands]
        seed = tools + [dict(kind=k, command=k, expected=identity(k), status=0) for k in ("ARTIFACT", "VERIFY")]
        if scope in derived.PARTIAL:
            seed = tools[:2]
            monkeypatch.setitem(derived.PARTIAL, scope, len(seed))
            monkeypatch.setattr(derived, "edit", lambda scope, index, command: command)
        monkeypatch.setitem(derived.PINS, derived.SCOPES[scope],
                            (identity("partial"), identity(seed), identity(derived.actions(scope, seed))))
        if scope == derived.FIT_SCOPE:
            monkeypatch.setattr(derived, "FIT_PINS", derived.PINS["fasttext"])
        monkeypatch.setattr(derived, "load", lambda *a: dict(id="seed", ops=seed))
    register(base, pilot=scope, design=True)
    entries = check_registration(base, online=True)
    if scope in derived.PARTIAL:
        assert entries[0]["limits"]["reproducibility_note_sha256"] == identity(flash.reproducibility_note(scope))
    else:
        assert "reproducibility_note_sha256" not in entries[0]["limits"]
    assert all(r["schedule"] == flash.DESIGNED for r in entries)
    if scope == "maven-bpo":
        assert entries[0]["limits"]["feedback_policy"]["capture_bytes"] == flash.MAVEN_CAPTURE
        assert flash.maven_settings().items() <= entries[0]["limits"].items()
    with pytest.raises(ValueError):
        register(base, pilot=scope)
    monkeypatch.setattr(isolation, "require_offline", lambda: None)
    monkeypatch.setattr(collect, "sampling_lease", nullcontext)
    provenance.load_asb_runtime()
    import zero_residency
    monkeypatch.setattr(zero_residency, "audit_zero_residency", lambda *args: None)
    monkeypatch.setattr(sampling, "physical_paths", lambda *args: None)
    for module, method in [(shared_tree, "plan"), (shared_frontier, "pause"), (shared_frontier, "winner")]:
        monkeypatch.setattr(module, method, lambda *a, **k: pytest.fail("automatic decision"))
    pack = "python3 compress.py /app/c4_sample /app/shards >log"
    execute = Path.exec

    async def respond(path, command, kind="TOOL"):
        result = await execute(path, command, kind)
        if scope != "c4" and command == "pwd":
            result["stdout"] = "4 passed in " + ("1.34" if path.name == "natural" else "2.18") + "s"
            path.path["ops"][-1]["expected"] = identity(result)
        if scope == "c4" and kind == "TOOL":
            evidence = dict(empty_evidence(), observed=None)
            if command == pack:
                evidence.update(pack="ambiguous", observed=dict(generation=1, files=1, bytes=30,
                                                               max_bytes=30, max_entries=1))
            result.update(c4_frontier=evidence)
            path.path["ops"][-1]["expected"] = identity(result)
        return result

    branch = 0
    def choose(data):
        nonlocal branch
        n = len(data["history"])
        commands = ["pwd", "find input", "python3 write.py", pack, "python3 restore.py", "python3 compare.py"]
        if n == len(commands):
            return "submit", None
        if flash.BRANCH_NOTE in data["feedback_rules"]:
            return "attempt", "python3 extra.py"
        if n == 4:
            branch += 1
            if branch == 2:
                return "attempt", "python3 revise.py"
        return "attempt", commands[n]

    async def decide(engine, request):
        key = request["key"]
        if key == "cuts":
            values = dict(cuts=[3, 4])
        elif key.endswith("boundary"):
            values = dict(until=[1, 3, 4, None][int(key[1])])
        elif key.endswith("winner"):
            gen = int(key[1])
            paths = request["paths"]
            values = dict(winner=f"g{gen}p0" if gen < 3 else None,
                          progress=dict.fromkeys(paths, 1 if gen < 3 else None), reasons=dict.fromkeys(paths, "tie"))
        elif retained and key == "t0":
            values = dict(source=None, depth=0, reason="root", retain=1)
        elif retained and key.startswith("c"):
            values = dict(until=[3, 4, None][int(key[1])])
        elif retained and key != "t4":
            i = int(key[1])-1
            values = dict(source="extra/s0", depth=[1, 3, 4][i], reason=["early", "middle", "deep"][i])
        elif retained:
            values = dict(cuts=[1, 3, 4], sources=["extra/s1", "extra/s2", "extra/s0", "extra/s3"],
                          successors=["check", "revise"], first_attempt=2, progress=4)
        elif key in ("t0", "t1"):
            values = dict(source="rollout-bpo/trunk2", depth=1 if key == "t0" else 3,
                          reason="early" if key == "t0" else "middle")
        else:
            boundary = dict(first_pack=4, packed=4) if scope == "c4" else dict(first_attempt=2, progress=4)
            leaf = "b0p0" if scope == "c4" else "b1p0"
            values = dict(cuts=[1, 3, 4], sources=["extra/s0", "extra/s1", "rollout-bpo/trunk2", "rollout-bpo/"+leaf],
                          successors=["restore", "revise"], **boundary)
        row = dict(review=identity(request), why="fixture", **values)
        directory = engine.out / "design"
        directory.mkdir(exist_ok=True)
        design.publish(directory / (key + ".request"), dict(request, review=identity(request), io=[]))
        design.answer(base, row)
        return row

    monkeypatch.setattr(Path, "exec", respond)
    monkeypatch.setattr(design, "receive", decide)
    mock_epcc(monkeypatch, choose, native=True)

    async def run():
        probe = flash.client(base / "flash/probe.jsonl", "probe", RequestQueue(base / "queue"),
                             key="fixture-secret", native=True)
        await probe.decide(flash.NATIVE_PROBE, "probe")
        for entry in entries:
            await submit_batch(base, entry, epcc=True)
            path = base / "upstream/sample" / entry["graph"] / "result.json"
            path.write_text(json.dumps(dict(json.loads(path.read_bytes()), events=[])))
    asyncio.run(run())
    collect.offline(base, None)
    public = tmp_path / "public"
    for name in ("frozen", "audit"):
        shutil.copytree(base / name, public / name)
    plan, current = suite.plan(public, scope=scope)
    bpo, *rest = [json.loads(p.read_bytes()) for p in plan]
    assert current and len(bpo["waves"]) == 4 and bpo["natural"]["id"] == "natural"
    assert all(p["id"] != "natural" for p in sampling.segments(bpo))
    if scope != "c4":
        assert bpo["limits"]["prefix"] == flash.TOOL_PREFIX
        assert bpo["natural"]["ops"][0]["expected"] != bpo["waves"][0]["paths"][0]["ops"][0]["expected"]
        if scope in derived.SCOPES:
            from evaluation.workloads.common.graphs.bpo_screen import revisions
            raw = json.loads((base / "upstream/sample" / entries[0]["graph"] / "trajectory.json").read_bytes())
            steps = revisions(base, raw)
            assert len(steps) == len(bpo["natural"]["ops"]) and steps[0]["rules"] == "stdout/test-duration"
            assert steps[0]["current_feedback"] != steps[0]["rebuilt_feedback"]
            first = bpo["natural"]["ops"][0]
            rebuilt = bpo["waves"][0]["paths"][0]["ops"][0]
            assert first["expected"] != rebuilt["expected"]
            assert first["replay_expected"] == rebuilt["replay_expected"]
            assert not shared.same_step({}, first, rebuilt)
            depth = derived.PARTIAL.get(scope, len(seed)-1)
            assert all(("inference" in t) == (i >= depth) for i, t in enumerate(bpo["turns"]["natural"]))
            assert all((s["source_command"] is not None) == (i < len(seed)) for i, s in enumerate(steps))
            for key in ("status", "command", "replay_expected", "replay_rules"):
                assert not shared.same_step(bpo, {**rebuilt, key: None}, first)
            changed = deepcopy(bpo)
            changed["turns"]["natural"][0]["reuse"]["expected"] = "a"*64
            changed["digest"] = graph_id(changed)
            with pytest.raises(ValueError, match="derived actions"):
                validate(changed)
        assert not rest and bpo["strategy"] == shared.BPO and len(bpo["waves"][-1]["paths"]) == 4
        assert "observe" not in bpo["limits"]
        source, record = comparison.select(public, bpo["task"])
        assert record["digest"] == bpo["digest"] and source in plan
        with pytest.raises(ValueError, match="separate BPO comparison"):
            suite.suite(public, tmp_path / "report")
        with pytest.raises(ValueError):
            suite.plan(public, scope=bpo["task"])
        if scope != derived.PYTEST_SCOPE:
            return

        # Exercise the real registration, donor lookup, billing and freeze with
        # the same BPO in an independently writable continuation directory.
        from evaluation.workloads.common.graphs import rollout_inventory as inventory
        from evaluation.workloads.runner.events import canonical
        original = source.read_bytes()
        continued = tmp_path / "continued"
        for name in ("upstream", "flash"):
            shutil.copytree(base / name, continued / name)
        base = continued
        (base / "anchor.json").write_bytes(original)
        extended = inventory.registration(**inventory._scope(dict(entries[0], continued_from=bpo["digest"])))
        (base / inventory.FLASH_REGISTRATION).write_bytes(canonical(extended) + b"\n")
        inventory.check_binding(bpo, extended)
        with pytest.raises(ValueError, match="wrong continuation anchor"):
            inventory.check_binding(dict(bpo, digest="0"*64), extended)
        for entry in extended[1:]:
            asyncio.run(submit_batch(base, entry))
            path = base / "upstream/sample" / entry["graph"] / "result.json"
            path.write_text(json.dumps(dict(json.loads(path.read_bytes()), events=[])))
        collect.offline(base, None)
        paths = inventory.approved(base)
        assert paths[0].read_bytes() == source.read_bytes() == original
        rest = [json.loads(p.read_bytes()) for p in paths[1:]]
        assert all(g["continued_from"] == bpo["digest"] for g in rest)
    patr, tv = rest
    assert [len(w["paths"]) for w in tv["waves"]] == [1, 1, 1, 4]
    for graph, key, change in [(bpo, "cuts", dict(cuts=[2, 4])), (patr, "g0-winner", dict(winner="g0p1")),
                               (patr, "g1-boundary", dict(until=4))]:
        changed = deepcopy(graph)
        changed["design"][key].update(change)
        changed["digest"] = graph_id(changed)
        with pytest.raises(ValueError):
            validate(changed)
    if retained:
        assert len(tv["requests"]) == 4
        assert [p["parent"] for p in tv["supplements"][-3:]] == ["s0p0", "s0p1", "s0p2"]
        assert all("reuse" not in t for p in tv["supplements"] for t in tv["turns"][p["id"]])
        changed = deepcopy(tv)
        changed["supplements"][-1]["parent"] = "s0p0"
        changed["digest"] = graph_id(changed)
        with pytest.raises(ValueError):
            validate(changed)
    tv["design"]["t4" if retained else "t2"]["cuts"][2] = 3
    with pytest.raises(ValueError):
        shared.check_sources(tv, {shared.BPO: bpo, shared.PATR: patr})


@pytest.mark.parametrize("pilot", ["dbt-bpo", "tokens-bpo", "tokens-derived-bpo"])
def test_removed_workloads_cannot_be_registered(tmp_path, pilot):
    with pytest.raises(ValueError, match="unsupported Codex design scope"):
        register(tmp_path, pilot=pilot, design=True)
    assert not list(tmp_path.iterdir())


def test_verification_stops_issuing_but_keeps_inflight_replies(monkeypatch):
    from types import SimpleNamespace
    from evaluation.workloads.common.sampling import billing

    names = [f"t{i}" for i in range(4)]
    sent, returned = [], []
    pool = {n: dict(id=n, ops=[dict(command=c, role="attempt", expected=identity(c))
                              for c in ("first", "never")]) for n in names}
    sampler = SimpleNamespace(turns={}, history={None: []}, lineage={None: []}, strategy=shared.TV, provider=None,
                              schedule=flash.DESIGNED, spec={}, task="fasttext", prompt=lambda *a, **kw: None)
    graph = dict(schedule=flash.DESIGNED, strategy=shared.TV)
    monkeypatch.setattr(shared, "previous", lambda *a: {})
    monkeypatch.setattr(shared, "sources", lambda *a: ({}, pool))
    monkeypatch.setattr(design, "tv_plan", lambda *a: dict(sources=names))
    monkeypatch.setattr(billing, "record_unmetered_tv", lambda _: None)

    async def review(*args):
        pass

    async def wave(jobs):
        async with asyncio.TaskGroup() as group:
            for name, parent, run in jobs:
                group.create_task(run(Path(name, parent)))

    original = Path.exec
    async def execute(path, command):
        sent.append(command)
        await asyncio.sleep(0)
        returned.append(path.name)
        return await original(path, command)

    def compare(graph, op, source):
        if len(returned) == 1:
            raise ValueError("first divergence")

    monkeypatch.setattr(Path, "exec", execute)
    monkeypatch.setattr(design, "review", review)
    monkeypatch.setattr(shared, "checked_step", compare)
    monkeypatch.setattr(shared, "public_op", lambda g, op: op)
    session = shared.Session(sampler, graph, None)
    with pytest.raises(ValueError, match="first divergence"):
        asyncio.run(session.tv(SimpleNamespace(wave=wave)))
    assert sent == ["first"] * 4 and sorted(returned) == names
