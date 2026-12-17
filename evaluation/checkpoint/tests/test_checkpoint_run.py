"""Offline checks of the application prefixes, controls and restore checks."""
import asyncio
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from evaluation.checkpoint import report, run


@pytest.mark.parametrize("app,source,names,audit", [
    ("django", "django-patr", [["g0r2"], ["g1r2"], ["g2r0", "g2r1"]], "g0r2"),
    ("ruff", "ruff-bpo", [["trunk1"], ["trunk2"]], "trunk2"),
])
def test_fragment_keeps_original_commands_feedback_waits_and_saves(app, source, names, audit):
    original = json.loads((run.GRAPHS / (source + ".json")).read_bytes())
    original_paths = {p["id"]: p for w in original["waves"] for p in w["paths"]}
    cost = run.fragment(app)
    probe = run.fragment(app, diagnostic=True)
    for graph in (cost, probe):
        assert graph["source"] == run.graph_id(original)
        assert graph["input"] == original["input"] and graph["task"] == original["task"]
        assert run.validate(graph) == 2 and graph["capacity"] == max(map(len, names))
        assert [w["paths"] for w in graph["waves"][:len(names)]] == [
            [original_paths[b] for b in wave] for wave in names]
        assert not any(w["release"] for w in graph["waves"][:-1])
        assert graph["waves"][-1]["release"] == [names[1][0], names[0][0]]
    assert not cost["diagnostic"] and len(cost["waves"]) == len(names)
    assert probe["diagnostic"] and len(probe["waves"]) == len(names) + 1
    assert probe["waves"][-1]["paths"] == [dict(id="audit", parent=audit, save=None, ops=[])]
    assert probe["digest"] != cost["digest"]


def test_controls_do_not_sample_timed_runs_or_inject_faults_into_baselines():
    for app, stride in (("django", "1"), ("ruff", "128")):
        assert run.controls(app, "A", False) == {}
        for arm in ("M", "C", "W", "T", "B", "TB"):
            flags = run.controls(app, arm, False)
            assert flags == dict(handoff_mode="0" if arm in ("M", "C") else "2",
                                 discard_handoff="Y" if arm in ("T", "TB") else "N",
                                 discard_sample="0", discard_timeout="N", discard_reuse="N")
            if arm not in ("M", "C"):
                assert run.controls(app, arm, True) == dict(flags, discard_sample=stride)
        for arm in ("A", "M", "C"):
            with pytest.raises(ValueError):
                run.controls(app, arm, True)
        with pytest.raises(ValueError):
            run.controls(app, "fault", False)
    with pytest.raises(ValueError):
        run.controls("ruff", "fault", True)
    assert run.controls("django", "fault", True) == dict(
        run.controls("django", "T", True), discard_timeout="Y")


def test_background_limit_readback_only_on_cold_start(monkeypatch):
    calls = []

    async def fake_python(p, code):
        calls.append(p.parent)
        return json.dumps(dict(dirty_background_bytes=answer))

    monkeypatch.setattr(run, "python", fake_python)
    obs = run.Observe("ruff", "TB", False)
    cold = SimpleNamespace(parent=None)
    answer = 0
    with pytest.raises(ValueError, match="background"):
        asyncio.run(obs.start(cold))
    answer = 96 << 20
    asyncio.run(obs.start(cold))
    asyncio.run(obs.start(SimpleNamespace(parent="trunk1")))
    assert obs.settings["dirty_background_bytes"] == answer and calls == [None, None]


def test_child_checks_require_matching_generation_file_block_and_sealed_page(monkeypatch):
    digest = sha256(b"f" * 4096).hexdigest()
    page = dict(ino=12, igen=3, index=0, sector=16, installed=True,
                source_match=True, original_sha256=digest)

    async def reply(p, code):
        return json.dumps([p])

    monkeypatch.setattr(run, "python", reply)
    ok = [12, 3, digest, digest]
    assert asyncio.run(run.check_children(ok, [page])) == [ok]
    for evidence, pages in (([12, 4, digest, digest], [page]),
                            ([12, 3, digest, "bad"], [page]),
                            ([12, 3, "bad", "bad"], [page]),
                            (ok, [dict(page, source_match=None)]), (ok, [page, page])):
        with pytest.raises(ValueError):
            asyncio.run(run.check_children(evidence, pages))


def test_parent_exit_waits_snapshot_identity_and_release_order():
    graph = run.fragment("ruff", diagnostic=True)
    events = []
    start = 0
    for wave in graph["waves"]:
        path, = wave["paths"]
        branch, parent = path["id"], path["parent"]
        if parent:
            events.append(dict(kind="FORK", branch_id=branch, parent_branch_id=parent,
                               snapshot_id=parent, start_ns=start))
        for op in path["ops"]:
            if op["kind"] == "WAIT":
                events.append(dict(kind="WAIT", branch_id=branch, start_ns=start,
                                   end_ns=start + op["ns"]))
                start += op["ns"]
        if path["save"]:
            events.append(dict(kind="SNAPSHOT", branch_id=branch, snapshot_id=branch, end_ns=start))
        events.append(dict(kind="RETIRE", branch_id=branch, start_ns=start+1, end_ns=start+2))
        start += 3
    events.extend(dict(kind="RELEASE", branch_id=b, snapshot_id=b, start_ns=start)
                  for b in graph["waves"][-1]["release"])
    report.check_path(events, graph)
    for kind, change in (("FORK", dict(start_ns=0)), ("FORK", dict(snapshot_id="other")),
                         ("RELEASE", dict(start_ns=1)), ("WAIT", dict(end_ns=0))):
        index = next(i for i, e in enumerate(events) if e["kind"] == kind)
        broken = events.copy()
        broken[index] = dict(events[index], **change)
        with pytest.raises(ValueError):
            report.check_path(broken, graph)
    with pytest.raises(ValueError):
        report.check_path(events[:-1], graph)


def test_restored_build_reads_are_bound_to_selected_ordinals(monkeypatch):
    async def reply(p, code):
        return json.dumps(p)

    monkeypatch.setattr(run, "python", reply)
    page = dict(ino=12, igen=3, logical=4096, ordinal=128, sector=16, installed=True,
                source_match=True, sector_match=True, block_phase="before", original_sha256="correct")
    samples = dict(pages=[page, dict(page, ordinal=256, installed=False)])
    asyncio.run(run.check_build_pages([[128, "correct", "correct"]], samples))
    assert samples["selected"] == 1 and samples["checked_ordinals"] == [128]
    with pytest.raises(ValueError):
        asyncio.run(run.check_build_pages([[128, "old", "correct"]], samples))
