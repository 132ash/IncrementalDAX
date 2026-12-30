"""Offline controls only. No model, service, VM or frozen user input is required."""
import csv
from importlib import import_module
import json

import pytest

from evaluation.workloads.common.graphs import rollout_inventory
from evaluation.workloads.common.sampling import flash
from evaluation.workloads.runner import run
from evaluation.workloads.runner.backends import BRANCH_VARIANTS
from evaluation.setup.experiment.readiness import validate_ready
from evaluation.setup.experiment.readiness import CPUS
from evaluation.workloads.common.replay import cost, receipts, suite
from evaluation.checkpoint.rollout import pages


@pytest.mark.parametrize("pilot", ["c4", "maven", None])
def test_shared_sweep_is_one_clean_round_per_graph(tmp_path, monkeypatch, pilot):
    entries = rollout_inventory.registration(pilot=pilot, batch_id="1" * 32)
    labels = [row["graph"] for row in entries]
    graphs = {tmp_path / "frozen" / (e["graph"] + ".json"): dict(e, digest=e["graph"], waves=[dict(paths=[{}]*4)])
              for e in entries}
    monkeypatch.setattr(suite, "approved", lambda base, **kw: list(graphs))
    monkeypatch.setattr(cost, "approved_rollout", lambda *a: list(graphs))
    monkeypatch.setattr(cost, "read", lambda _: dict(build_id="build"))
    monkeypatch.setattr(cost, "shared_seed", lambda _: None)
    for module in (suite, cost):
        monkeypatch.setattr(module, "read_graph", graphs.__getitem__)
        monkeypatch.setattr(module, "leaves", lambda _: pytest.fail("built solo projections"))
    monkeypatch.setattr(pages, "report", lambda *a, **kw: pytest.fail("scheduled a diagnostic"))
    launches, released = [], []
    def execute(base, name, order, **options):
        assert options["quiet_intervals"] == 20 and set(options["caps"].values()) == {12}
        assert set(options["graph_paths"].values()) == set(graphs)
        launches.append((name, order, options["clear"]))
    monkeypatch.setattr(cost, "execute", execute)
    monkeypatch.setattr(cost, "release_runtime", lambda path, row: released.append(path.parents[2].name))
    def report(base, batch, label, arm, graph, rnd, variant):
        pos = "SDI".index(variant) + 1
        begin = 10 * labels.index(label) + 2 * pos
        return dict(source=label, graph=label, digest=label, round=rnd, variant=variant, position=pos, solo=0,
                    build="build", backing=graph["task"], calls=1, saves=0, ends=1, passed=1,
                    precheck_ns=begin, finish_ns=begin+1, result_sha256=batch.name), []
    monkeypatch.setattr(cost, "report", report)
    for mode in ("run", "report"):
        out = tmp_path / mode
        suite.suite(tmp_path, out, run=mode == "run")
        assert {p.name for p in out.iterdir()} == {"cost.csv", "effects.csv", "status.csv"}
        expected = [(f"{p.stem}-r1-{v}", [(p.stem, "C" if v == "I" else "S")], v == "D")
                    for p in graphs for v in "SDI"]
        assert launches == expected and released == [name for name, _, _ in expected]
        for table, count in (("status", 1), ("cost", 3), ("effects", 2)):
            with (out / (table + ".csv")).open() as f:
                rows = list(csv.DictReader(f))
            assert len(rows) == count * len(graphs)
            if table == "status":
                assert all(r["diagnostics"] == "excluded" and r["timing"] == "verified" and r["solo_paths"] == "0"
                           for r in rows)
            if mode == "report":
                assert (tmp_path / "run" / (table + ".csv")).read_bytes() == (out / (table + ".csv")).read_bytes()


def test_shared_controls_fail_before_any_run(tmp_path, monkeypatch):
    sources = [tmp_path / "frozen" / f"maven-rollout-{s}.json" for s in ("bpo", "tvcache", "patr")]
    graphs = {p: dict(digest=p.stem, strategy=p.stem[6:], schedule=flash.SHARED_SCHEDULE,
                      waves=[dict(paths=[{}]*4)]) for p in sources}
    tv = import_module("evaluation.test1-e2e.maven.scripts.tvcache_compare")
    for module in (suite, tv):
        monkeypatch.setattr(module, "approved", lambda *a, **k: sources)
        monkeypatch.setattr(module, "read_graph", graphs.__getitem__)
    for name in (*run.API_KEYS, "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cost, "approved_rollout", lambda *a: sources)
    monkeypatch.setattr(cost, "read_graph", graphs.__getitem__)
    monkeypatch.setattr(cost, "shared_seed", lambda _: pytest.fail("started timing"))
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="all three graphs"):
        tv.compare(tmp_path, out, run=True)
    for options in (dict(rounds=["r1", "r2"]), dict(solo=True)):
        with pytest.raises(ValueError, match="one S/D/I"):
            cost.matrix(tmp_path, sources[0], run=True, **options)
    for size in (1, 2):
        graphs[sources[-1]]["waves"][0]["paths"] = [{}] * size
        with pytest.raises(ValueError, match="four VMs"):
            suite.suite(tmp_path, out, run=True)
    graphs[sources[-1]]["waves"][0]["paths"] = [{}] * 5
    with pytest.raises(ValueError, match="four VMs"):
        suite.suite(tmp_path, out, run=True)
    assert not out.exists()
    graphs[sources[-1]]["waves"][0]["paths"].pop()
    monkeypatch.setattr(cost, "read", lambda _: dict(build_id="build"))
    def fail(base, source, rounds, *, run, solo):
        assert source == sources[0] and run and rounds == ["r1"] and not solo
        raise ValueError("first divergence")
    monkeypatch.setattr(cost, "matrix", fail)
    with pytest.raises(ValueError, match="first divergence"):
        suite.suite(tmp_path, out, run=True)
    with (out / "status.csv").open() as f:
        assert [r["timing"] for r in csv.DictReader(f)] == ["incomplete", "pending", "pending"]


def test_seed_requires_same_payload_inodes_and_private_metadata(tmp_path):
    for arm in "SC":
        directory = tmp_path / "seed/prepared-caches" / BRANCH_VARIANTS[arm]
        root = directory / "image"
        root.mkdir(parents=True)
        data, meta = root / "body", root / "meta.json"
        meta.write_text("{}")
        if arm == "S":
            data.write_text("payload")
            original = data
        else:
            data.hardlink_to(original)
        rows = []
        for path in (data, meta):
            path.chmod(0o444)
            info = path.stat()
            rows.append(dict(path=path.name, metadata=path == meta, device=info.st_dev, inode=info.st_ino,
                             mtime_ns=info.st_mtime_ns, size=info.st_size))
        prep = dict(root=str(root), spec=dict(images=["task"]), files=rows, preparation_cgroup=arm)
        pointer = directory / "image.json"
        pointer.write_text(json.dumps(prep))
    receipts.shared_seed(tmp_path)
    data.unlink()
    data.write_text("payload")
    data.chmod(0o444)
    rows[0].update(inode=data.stat().st_ino, mtime_ns=data.stat().st_mtime_ns)
    pointer.write_text(json.dumps(prep))
    with pytest.raises(ValueError, match="unmatched seed"):
        receipts.shared_seed(tmp_path)


def test_diagnostic_clear_label_and_quiet_window(tmp_path):
    samples = [dict(ns=i*10**9, queued=0, cpu=0, memory=0, io=0, sectors=0) for i in range(21)]
    ready = dict(order=[["graph", "D"]], node=0, cpus=CPUS, build="id", samples=samples)
    path = tmp_path / "ready.json"
    path.write_text(json.dumps(ready))
    for label in "DS":
        order = [("graph", label)]
        if label == "D":
            assert validate_ready(tmp_path, dict(build_id="id"), order, 20) == ready
        else:
            with pytest.raises(ValueError):
                validate_ready(tmp_path, dict(build_id="id"), order, 20)
    samples.pop()
    path.write_text(json.dumps(ready))
    with pytest.raises(ValueError, match="quiet interval"):
        validate_ready(tmp_path, dict(build_id="id"), [("graph", "D")], 20)


def test_unapproved_input_rejected_before_launch(tmp_path, monkeypatch):
    monkeypatch.delenv("EPCC_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    source = tmp_path / "frozen" / "maven-rollout-bpo.json"
    source.parent.mkdir()
    source.write_text("{}")
    with pytest.raises(ValueError, match="missing rollout batch audit"):
        run.approved_rollout(source, {})
    with pytest.raises(ValueError, match="missing rollout batch audit"):
        suite.suite(tmp_path, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    monkeypatch.setenv("EPCC_API_KEY", "test")
    with pytest.raises(ValueError, match="credentials"):
        run.approved_rollout(source, {})


def test_solo_must_derive_from_the_same_batch(tmp_path, monkeypatch):
    monkeypatch.delenv("EPCC_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    paths = [tmp_path / "frozen/maven-rollout-bpo.json"]
    monkeypatch.setattr(rollout_inventory, "approved", lambda base: paths)
    graph = dict(task="maven", strategy="rollout-bpo", digest="original", origin="epcc-flash")
    paths[0].parent.mkdir()
    paths[0].touch()
    with pytest.raises(ValueError, match="current EPCC Flash"):
        run.approved_rollout(paths[0], dict(graph, origin="codex-cli"))
    monkeypatch.setattr(run, "read_graph", lambda path: graph)
    solo = tmp_path / "solo/maven-rollout-bpo-solo-x.json"
    solo.parent.mkdir()
    solo.write_text("{}")
    projection = dict(strategy="rollout-single", source=graph, leaf="x")
    assert run.approved_rollout(solo, projection) == paths
    with pytest.raises(ValueError, match="foreign solo"):
        run.approved_rollout(solo, dict(projection, source=dict(graph, digest="foreign")))


def test_overlap_counts_only_restored_work_and_only_once():
    second = 10 ** 9
    samples = [dict(monotonic_ns=t*second, memory_current=t*2**30, memory_stat={}) for t in (0, 10)]
    events = [dict(kind="RETIRE", branch_id="root", start_ns=0, end_ns=1)]
    for branch, a, b in (("a", 2, 5), ("b", 3, 7), ("c", 4, 8)):
        events.extend([dict(kind="FORK", branch_id=branch, parent_branch_id="root",
                            start_ns=second, end_ns=a*second),
                       dict(kind="RETIRE", branch_id=branch, start_ns=b*second, end_ns=9*second)])
    row = cost.overlap(dict(events=events, rollout_start_monotonic_ns=0), samples)
    assert row["successor_s"] == 6 and row["successor_gib_s"] == 30
    assert row["concurrent_s"] == 4 and row["concurrent_gib_s"] == 20
    assert row["concurrent_avg_gib"] == 5
    events[0]["end_ns"] = second + 1
    with pytest.raises(ValueError, match="overlapping owner"):
        list(cost.intervals(events))
    row = cost.overlap(dict(events=[], rollout_start_monotonic_ns=0), samples)
    assert row["concurrent_avg_gib"] is None and row["concurrent_s"] == 0
    events[0]["end_ns"] = 1
    row = cost.overlap(dict(events=events[:3], rollout_start_monotonic_ns=0), samples)
    assert row["successor_s"] == 3 and row["concurrent_avg_gib"] is None


def test_order_and_effects_keep_both_baselines_and_undefined_ratios():
    rows = []
    for rnd, order in (("r1", "SDI"), ("r2", "IDS")):
        for pos, variant in enumerate(order, 1):
            start = 1+len(rows)*2
            rows.append(dict(graph="graph", round=rnd, variant=variant, position=pos, solo=False, digest="id",
                             seconds={"S": 8, "D": 2, "I": 4}[variant], ram_mib=0,
                             precheck_ns=start, finish_ns=start+1, result_sha256=str(start)))
    receipts.serial(rows)
    results = list(suite.effects(rows))
    assert [row["seconds_pct"] for row in results] == [-50, 100, -50, 100]
    assert all(row["ram_mib_pct"] is None and row["first_p95_ms_pct"] is None for row in results)
    for invalid in (rows[:-1], rows + rows, rows[::-1]):
        with pytest.raises(ValueError):
            list(suite.effects(invalid))
    for invalid in (rows[::-1], rows[:-1] + [dict(rows[-1], precheck_ns=10)],
                    rows[:-1] + [dict(rows[-1], result_sha256=rows[0]["result_sha256"])]):
        with pytest.raises(ValueError):
            receipts.serial(invalid)


def test_no_fork_is_distinct_from_a_fork_with_no_observed_pair():
    report = dict(graph="id", comparisons={"D": pages.aligned(dict(D={}, I={}), "D", {})}, intersection={})
    empty, = pages.table(dict(report, branches=[]))
    assert empty["G_mib"] == 0 and empty["status"] == "no_fork"
    graph, parent = pages.table(dict(report, branches=["a"]))
    assert "G_mib" not in graph and parent["cut"] == "a" and parent["status"] == "no_observed_pair"


def test_failed_diagnosis_stops_sweep_without_shrinking_inventory(tmp_path, monkeypatch):
    inputs = [tmp_path / f"g{n}.json" for n in range(3)]
    monkeypatch.setattr(suite, "approved", lambda _: inputs)
    monkeypatch.setattr(suite, "read_graph", lambda source: dict(waves=[], digest=source.stem))
    monkeypatch.setattr(cost, "read", lambda _: {})
    def fail(source, *args, **kwargs):
        assert source == inputs[0]
        raise ValueError("feedback mismatch")
    monkeypatch.setattr(pages, "report", fail)
    monkeypatch.setattr(cost, "matrix", lambda *args, **kw: pytest.fail("started timing"))
    with pytest.raises(ValueError, match="feedback mismatch"):
        suite.suite(tmp_path, tmp_path / "report")
    with (tmp_path / "report/status.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert [row["graph"] for row in rows] == [p.stem for p in inputs]
    assert [row["diagnostics"] for row in rows] == ["incomplete", "pending", "pending"]
    assert all(row["timing"] == "pending" for row in rows)


@pytest.mark.parametrize("pilot,size", [(None, 24), ("maven", 3)])
def test_complete_sweep_reports_every_graph_including_no_forks(tmp_path, monkeypatch, pilot, size):
    rollout_inventory.register(tmp_path, pilot=pilot)
    entries = rollout_inventory.check_registration(tmp_path)
    sources = [tmp_path / "frozen" / (e["graph"] + ".json") for e in entries]
    monkeypatch.setattr(suite, "approved", lambda _: sources)
    monkeypatch.setattr(suite, "read_graph", lambda p: dict(waves=[], digest=p.stem))
    monkeypatch.setattr(cost, "read", lambda _: dict(build_id="same"))
    clock = iter(range(1, 1000, 2))
    def evidence(source):
        begin = next(clock)
        return dict(precheck_ns=begin, finish_ns=begin+1, backing=source.stem.split("-")[0],
                    result_sha256=str(begin))
    checked = []
    def diagnosis(source, batches, manifest, *, run):
        assert not run and len(batches) == 3
        checked.append(source)
        runs = {v: dict(**evidence(source), cuts={}, operations={}) for v in "SDI"}
        pair = {b: pages.aligned({b: {}, "I": {}}, b, {}) for b in "SD"}
        return dict(graph=source.stem, build="same", branches=[], runs=runs,
                    comparisons=pair, intersection=pair)
    def costs(base, source, rounds, *, run, solo):
        assert not run and solo and checked == sources
        return [dict(**evidence(source), source=source.stem, graph=source.stem, digest=source.stem,
                     build="same", round=r, variant=v, position=n, solo=0)
                for r in rounds for n, v in enumerate(cost.ORDER[r], 1)], []
    monkeypatch.setattr(pages, "report", diagnosis)
    monkeypatch.setattr(cost, "matrix", costs)
    out = tmp_path / "out"
    suite.suite(tmp_path, out)
    for table, per_graph in (("status", 1), ("diagnostics", 3), ("sharing", 4), ("cost", 6), ("effects", 4)):
        with (out / (table + ".csv")).open() as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == per_graph * size
        assert {r["graph"] for r in rows} == {p.stem for p in sources}
        if table == "status":
            assert all(r["diagnostics"] == r["timing"] == "verified" for r in rows)
