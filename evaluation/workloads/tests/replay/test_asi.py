"""Complete an audited pair exactly once. The original batch is read-only."""
import csv
import json
from types import SimpleNamespace

import pytest

from evaluation.workloads.common.replay import asi
from evaluation.workloads.runner.events import identity
from evaluation.workloads.tasks.cython import display


def test_octree_probe_checks_return_shape_and_progress():
    original = dict(stdout="imports OK\n" + display._SAMPLE, stdout_truncated=False, exit_code=0)
    key = identity(original)
    op = dict(kind="TOOL", command="simplify(runs=2)", expected=key)
    reference = dict(kind="octree", command=identity(op["command"]))
    runtime = dict(digest=display.DIGEST, probes={key: reference})
    changed = original["stdout"].replace("86", "84").replace("28", "31")
    assert display.restore(op, dict(original, stdout=changed), runtime) == original
    short = changed.replace("\rRun 1 of 2, 84 points remain\n", "")
    assert display.restore(op, dict(original, stdout=short), runtime) == original
    for before, after in (("imports OK", "failure"), ("100", "101"), ("84", "30"), ("2,", "3,"),
                          ("(31,", "(30,"), (", 3)", ", 4)"), ("31", "101")):
        with pytest.raises(ValueError):
            display.restore(op, dict(original, stdout=changed.replace(before, after)), runtime)


def test_hidden_cython_output_must_match_both_full_streams():
    def observation(seconds, middle=b"x"):
        data = f"1 failed, 17 passed in {seconds}s\n".encode() + b"a"*12288 + middle + b"b"*12288
        return display._capture(data), data[12288:-12288].decode()

    original, mid = observation("1.23")
    key = identity(original)
    op = dict(kind="TOOL", command="cat test.log", expected=key)
    ref = dict(kind="duration", command=identity(op["command"]), times=["1.23"], middle=mid)
    runtime = dict(digest=display.DIGEST, probes={key: ref})
    assert display.restore(op, observation("0.99")[0], runtime) == original
    with pytest.raises(ValueError):
        display.restore(op, observation("0.99", b"y")[0], runtime)


@pytest.mark.parametrize("reuse,retest,current", [
    (False, None, True), (False, None, False), (True, None, False),
    (False, "limited", False), (False, "budget", False),
])
def test_only_missing_arms_are_dispatched(tmp_path, monkeypatch, reuse, retest, current):
    base = tmp_path / "new"
    prior = tmp_path / "old" if reuse else None
    task = "maven" if retest == "budget" else "c4"
    source = base / "frozen" / f"{task}-rollout-bpo.json"
    executed, retired = [], []
    if current:
        base.mkdir()
        (base / "asi.json").write_text(json.dumps(dict(caps_gib=asi.ASI_CAPS, order="SIA")))
    if retest:
        base.mkdir()
        (base / f"{retest}-source.json").write_text('"original"')
        for variant in "SI":
            with pytest.raises(ValueError, match="only AgentENV"):
                asi.asi_cap(base, asi.arm_for(variant))
    if prior:
        for v in "SI":
            asi.folder(prior, source.stem, v).mkdir(parents=True)
    monkeypatch.setattr(asi, "locked", lambda path: (source, prior))
    monkeypatch.setattr(asi, "read_graph", lambda p: {"digest": "d"})
    monkeypatch.setattr(asi, "approved_rollout", lambda *a: [source])
    monkeypatch.setattr(asi.receipts, "shared_seed", lambda p, **kw: None)

    def launch(root, name, order, **kw):
        assert root == base and kw["asi"] and not kw.get("clear")
        assert kw["caps"] == {source.stem: 32 if retest or current and name.endswith("-A") else 12}
        executed.append(name[-1])
        (root / name).mkdir(parents=True)

    def report(root, batch, label, arm, graph, rnd, variant):
        assert batch.is_dir() and arm == asi.arm_for(variant)
        assert root == (prior if reuse and variant != "A" else base)
        n = "SIA".index(variant)
        row = dict(variant=variant, digest="d", source="d", peak_live=4, solo=0, saves=1,
                   clear_ms=0, attempted=0, cleared=0, skipped=0, resident=0,
                   calls=10, ends=5, passed=1, first_count=4, backing=1, build=1,
                   precheck_ns=2*n+1, finish_ns=2*n+2, result_sha256=variant)
        return row, [dict(cut="trunk0", variant=variant)]

    def release(cell, row):
        assert cell.is_relative_to(base)
        (cell.parents[2] / "runtime-released.json").touch(exist_ok=False)
        retired.append(row["variant"])

    monkeypatch.setattr(asi.readiness, "execute", launch)
    monkeypatch.setattr(asi.cost, "report", report)
    monkeypatch.setattr(asi.receipts, "release_runtime", release)
    monkeypatch.setattr(asi.bpo, "check_release", lambda p: None)
    if retest:
        for options in (dict(pair=True, run=True), dict(limited=True)):
            with pytest.raises(ValueError, match="strict A"):
                asi.compare(base, tmp_path / "invalid", **options)
    else:
        asi.compare(base, tmp_path / "pair", run=True, pair=True)
    assert executed == retired == ([] if reuse or retest else list("SI"))
    asi.compare(base, tmp_path / "all", run=True)
    asi.compare(base, tmp_path / "repeat", run=True)
    assert executed == retired == (["A"] if reuse or retest else list("SIA"))
    with (tmp_path / "all/cost.csv").open() as stream:
        rows = list(csv.DictReader(stream))
        assert [r["variant"] for r in rows] == (["A"] if retest else list("SIA"))
        if current:
            assert [r["cap_gib"] for r in rows] == ["12", "12", "32"]
        else:
            assert rows[-1].get("cap_gib") == ("32" if retest else None)
    for name in ("cost.csv", "saves.csv", "status.csv"):
        assert (tmp_path / "all" / name).read_bytes() == (tmp_path / "repeat" / name).read_bytes()


def test_reused_run_cannot_launch_s_or_i(tmp_path, monkeypatch):
    source = tmp_path / "frozen" / "maven-rollout-bpo.json"
    monkeypatch.setattr(asi, "locked", lambda base: (source, tmp_path / "prior"))
    monkeypatch.setattr(asi, "read_graph", lambda p: {})
    for v in "SI":
        out = asi.folder(tmp_path, source.stem, v)
        args = SimpleNamespace(arm=out.name, replay=source, target=out.parents[2] / "target.json",
                               out=out, cap=12, audit_release=False, clear_cache=False)
        with pytest.raises(ValueError, match="duplicate"):
            asi.authorize(args, {})


def test_capped_observations_stay_out_of_accepted_timings(tmp_path, monkeypatch):
    (tmp_path / "asi.json").write_text("{}")
    record = dict(cap_hits=2)
    monkeypatch.setattr(asi.cost, "_observation", lambda *a, **kw: (record, []))
    args = (tmp_path, None, None, "A", None, "r1", "A")
    with pytest.raises(ValueError, match="failed run"):
        asi.cost.report(*args)
    assert asi.cost.limited_upstream(*args)[0] == record
    with pytest.raises(ValueError, match="read-only"):
        asi.compare(tmp_path, tmp_path / "observed", run=True, limited=True)
    record["cap_hits"] = 0
    with pytest.raises(ValueError, match="limited observation"):
        asi.cost.limited_upstream(*args)


def test_retest_requires_original_released_and_capped_receipt(tmp_path, monkeypatch):
    base, old = tmp_path / "new", tmp_path / "old"
    source = base / "frozen/c4-rollout-bpo.json"
    original = old / "frozen" / source.name
    for path in (source, original):
        path.parent.mkdir(parents=True)
        path.write_text("{}")
    record = dict(upstream_build="a", digest="d")
    row = dict(build="a", digest="d", result_sha256="limited", cap_hits=0)
    (old / "asi.json").write_text("{}")
    monkeypatch.setattr(asi, "read_graph", lambda p: {})
    monkeypatch.setattr(asi.cost, "_observation", lambda *a, **kw: (row, []))
    with pytest.raises(ValueError, match="released"):
        asi.bind_limited(base, source, record, old)
    monkeypatch.setattr(asi.bpo, "check_release", lambda p: None)
    with pytest.raises(ValueError, match="limited observation"):
        asi.bind_limited(base, source, record, old)
    row["cap_hits"] = 1
    asi.bind_limited(base, source, record, old)
    assert (record["order"], record["cap_gib"], record["limited_result"]) == ("A", 32, "limited")
    original.write_text("changed")
    with pytest.raises(ValueError, match="different original"):
        asi.bind_limited(base, source, record, old)


def test_budget_retest_binds_an_unlimited_original_and_rejects_other_sources(tmp_path, monkeypatch):
    base, old = tmp_path / "new", tmp_path / "old"
    source = base / "frozen/maven-rollout-bpo.json"
    for root in (base, old):
        (root / "frozen").mkdir(parents=True)
        (root / "frozen" / source.name).write_text("{}")
    lock = old / "asi.json"
    lock.write_text('{"order":"SIA"}')
    row = dict(build="a", digest="d", result_sha256="original", cap_hits=0)
    record = dict(task="maven", upstream_build="a", digest="d")
    monkeypatch.setattr(asi, "read_graph", lambda p: {})
    monkeypatch.setattr(asi.cost, "_observation", lambda *a, **kw: (row, []))
    monkeypatch.setattr(asi.bpo, "check_release", lambda p: None)
    target = record.copy()
    asi.bind_limited(base, source, target, old, budget=True)
    assert target == dict(record, order="A", cap_gib=32, baseline_result="original")
    with pytest.raises(ValueError, match="unexpected budget control"):
        asi.bind_limited(base, source, dict(record, task="c4"), old, budget=True)
    row["cap_hits"] = 1
    with pytest.raises(ValueError, match="failed run"):
        asi.bind_limited(base, source, record, old, budget=True)
    lock.write_text('{"order":"A"}')
    with pytest.raises(ValueError, match="unexpected budget control"):
        asi.bind_limited(base, source, record, old, budget=True)
    (base / "limited-source.json").touch()
    (base / "budget-source.json").touch()
    with pytest.raises(ValueError, match="mixed ASI sources"):
        asi.locked(base)


def test_current_agentenv_still_requires_both_released_predecessors(tmp_path, monkeypatch):
    lock = tmp_path / "asi.json"
    lock.write_text(json.dumps(dict(caps_gib=asi.ASI_CAPS, order="SIA")))
    source = tmp_path / "frozen/c4-rollout-bpo.json"
    cell = asi.folder(tmp_path, source.stem, "A")
    args = SimpleNamespace(target=cell.parents[2] / "target.json", out=cell, arm="A", replay=source, cap=32,
                           audit_release=False, clear_cache=False)
    monkeypatch.setattr(asi, "locked", lambda *a: (source, None))
    monkeypatch.setattr(asi, "read_graph", lambda *a: {})
    released = []
    monkeypatch.setattr(asi.bpo, "check_release", lambda path: released.append(path.name))
    monkeypatch.setattr(asi.readiness, "asi_manifest", lambda *a: {})
    monkeypatch.setattr(asi.readiness, "validate_ready", lambda *a: None)
    asi.authorize(args, {})
    assert released == ["S", "C"]
    for changed in (dict(A=12), dict(I=32), dict(S=32)):
        lock.write_text(json.dumps(dict(caps_gib=asi.ASI_CAPS | changed, order="SIA")))
        with pytest.raises(ValueError, match="memory limits"):
            asi.asi_cap(tmp_path, "A")


@pytest.mark.parametrize("task,cap", [("c4", 32), ("fasttext", 32), ("maven", 32), ("pdf", 32),
                                      ("xarray", 12), ("cython", 12)])
def test_followups_use_one_group_cap_for_all_arms(tmp_path, task, cap):
    assert asi.group_limit(task) == cap
    policy = dict(graphs={"patr": "a", "tvcache": "b"}, task=task, cap_gib=cap, order="SIA")
    lock = tmp_path / "asi.json"
    lock.write_text(json.dumps(policy))
    assert [asi.asi_cap(tmp_path, arm) for arm in "ASC"] == [cap] * 3
    lock.write_text(json.dumps(dict(policy, caps_gib=asi.ASI_CAPS)))
    with pytest.raises(ValueError, match="memory limits"):
        asi.asi_cap(tmp_path, "S")


def test_incomplete_followup_never_redispatched(tmp_path, monkeypatch):
    label = "c4-rollout-patr"
    source = tmp_path / "frozen" / (label + ".json")
    (tmp_path / "asi.json").write_text(json.dumps(dict(task="c4", graphs={label: "a"}, cap_gib=32, order="SIA")))
    asi.folder(tmp_path, label, "S").mkdir(parents=True)
    monkeypatch.setattr(asi, "registered", lambda *a: (source, None))
    monkeypatch.setattr(asi, "read_graph", lambda p: {"digest": "a"})
    monkeypatch.setattr(asi, "approved_rollout", lambda *a: [source])
    monkeypatch.setattr(asi.receipts, "shared_seed", lambda *a, **k: None)
    monkeypatch.setattr(asi.readiness, "execute", lambda *a, **k: pytest.fail("repeated dispatch"))
    monkeypatch.setattr(asi.cost, "report", lambda *a, **k: (_ for _ in ()).throw(ValueError("missing receipt")))
    with pytest.raises(ValueError, match="missing receipt"):
        asi.compare(tmp_path, tmp_path / "report", label=label, run=True)
    assert "incomplete" in (tmp_path / "report/status.csv").read_text()
