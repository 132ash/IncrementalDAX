"""Gates for a bounded reclaim and the predeclared bare-metal comparison."""
from importlib import import_module

import pytest

from evaluation.checkpoint.files import refault


def test_stock_rechecks_only_archived_plans_against_original_lock(tmp_path, monkeypatch):
    after = import_module("improvements.standard-kvm.scripts.after")
    repo = tmp_path / "repo"
    monkeypatch.setattr(after.paired, "REPO", repo)
    archive = tmp_path / "locked-inputs"
    plan = "improvements/standard-kvm/PLAN.md"
    backup = archive / plan
    backup.parent.mkdir(parents=True)
    backup.write_text("original")
    expected = {plan: after.sha(backup)}
    assert after.stock_inputs(tmp_path, {plan}, expected) == expected

    current = repo / plan
    current.parent.mkdir(parents=True)
    current.write_text("changed")
    with pytest.raises(ValueError, match="input drift"):
        after.stock_inputs(tmp_path, {plan}, expected)
    current.unlink()
    backup.write_text("changed")
    with pytest.raises(ValueError, match="input drift"):
        after.stock_inputs(tmp_path, {plan}, expected)
    backup.unlink()
    with pytest.raises(FileNotFoundError):
        after.stock_inputs(tmp_path, {plan}, expected)

    graph = "evaluation/workloads/graphs/xarray-bpo.json"
    (archive / graph).parent.mkdir(parents=True)
    (archive / graph).write_text("{}")
    with pytest.raises(FileNotFoundError):
        after.stock_inputs(tmp_path, {graph}, {graph: after.sha(archive / graph)})


def test_stock_checks_moved_fixture_and_retired_sources(tmp_path, monkeypatch):
    after = import_module("improvements.standard-kvm.scripts.after")
    repo = tmp_path / "repo"
    monkeypatch.setattr(after.paired, "REPO", repo)
    old = "evaluation/file_io/fixture.c"
    current = "evaluation/checkpoint/files/fixture.c"
    fixture = repo / current
    fixture.parent.mkdir(parents=True)
    fixture.write_text("same source")
    retired = "evaluation/AgentSandboxBench/scripts/monitor_profiles.py"
    archive = tmp_path / "locked-inputs" / retired
    archive.parent.mkdir(parents=True)
    archive.write_text("old monitor")
    original = {old: after.sha(fixture), retired: after.sha(archive)}
    assert after.stock_inputs(tmp_path, {current}, original) == {current: original[old]}
    fixture.write_text("changed")
    with pytest.raises(ValueError, match="input drift"):
        after.stock_inputs(tmp_path, {current}, original)
    fixture.write_text("same source")
    archive.write_text("changed")
    with pytest.raises(ValueError, match="archived source drift"):
        after.stock_inputs(tmp_path, {current}, original)


def test_reclaim_rechecks_only_this_cgroup(tmp_path, monkeypatch):
    group = tmp_path / "asb-eval-disposable"
    group.mkdir()
    (group / "memory.stat").write_text("file 8589934592\n")
    outcomes = iter([[1, 7], [1], []])
    monkeypatch.setattr(refault, "residency", lambda files, keys, evict: next(outcomes) if evict else None)
    inode = group.stat().st_ino
    with pytest.raises(ValueError, match="wrong reclaim"):
        refault.reclaim(group, inode+1, {}, [])
    assert not (group / "memory.reclaim").exists()
    attempts = refault.reclaim(group, inode, {}, [])
    assert [a["after"] for a in attempts] == [[1, 7], [1], []]
    assert (group / "memory.reclaim").read_text() == "2147483648 swappiness=0"
    monkeypatch.setattr(refault, "residency", lambda *args, **kw: [7])
    stuck = refault.reclaim(group, inode, {}, [])
    assert len(stuck) == 3 and stuck[-1]["after"] == [7]


def test_schedule_and_exact_cost_thresholds():
    mod = import_module("improvements.standard-kvm.scripts.compare")
    jobs = list(mod.after.schedule("final"))
    assert len(jobs) == 30 and len({j[0] for j in jobs}) == 30
    assert [j[1] for j in jobs if j[2] == "mmap"] == list("BOOBBO")
    assert [j[2] for j in jobs if j[1] == "B" and j[2].endswith("-bpo")] == [
        "xarray-bpo", "ruff-bpo", "ruff-bpo", "xarray-bpo", "xarray-bpo", "ruff-bpo"]
    values = dict(K=[1000000, 999000, 1000100], B=[999000, 1100000, 1200000], O=[900000, 1000001, 1400000])
    rows = []
    for label in (*mod.ORDERS, *mod.GRAPHS_K):
        for group, times in values.items():
            for n, t in enumerate(times, start=1):
                cost = 1050000 if group == "O" else t
                rows.append(dict(group=group, round=n, task=label, elapsed_ns=t, wall_ns=t,
                                 fork_median_ns=t, total_ns=cost, **{k:cost for k in mod.GUARDS}))
    gates = list(mod.compare(rows))
    assert len(gates) == 26 and sum(r["primary"] for r in gates) == 7
    assert all(r["O_pass"] != r["primary"] for r in gates)
    assert gates[0]["recovered"] == 0.99999
    with pytest.raises(ValueError, match="missing round"):
        list(mod.compare(rows[:-1]))
    with pytest.raises(ValueError, match="duplicate"):
        list(mod.compare(rows + rows[:1]))


def test_ruff_restore_keeps_frozen_prefix():
    from evaluation.workloads.runner.run import GRAPHS, first_tools, read_graph
    from evaluation.workloads.runner.metrics import quality
    source = read_graph(GRAPHS / "ruff-bpo.json")
    part = first_tools(source)
    assert part["waves"][0] == source["waves"][0]
    assert part["waves"][1]["paths"][0]["ops"] == source["waves"][1]["paths"][0]["ops"][:2]
    assert part["waves"][1]["release"] == ["trunk1"] and quality(part)["saves"] == 1
    assert quality(source)["calls"] == 90
    source["waves"][0]["paths"][0]["ops"][1]["command"] += " "
    with pytest.raises(ValueError, match="frozen Ruff"):
        first_tools(source)


def test_advice_joins_generation_and_counts_duplicates():
    report = import_module("improvements.standard-kvm.scripts.report")
    pp = [(i, None, (5, 1, i * 4096)) for i in range(4)]
    e = dict(index=5, generation=1, offset=0, length=8192, skip=0, submitted=8192,
             bytes=8192, failed=False, ns=10, ioctls=1)
    trace = dict(lost=0, events=[e, dict(e, generation=2), e])
    r = dict(advice_trace=trace, delta=dict(standard=3))
    stats = report.advice_stats(r, pp)
    assert stats["completed_pages"] == stats["repeat_pages"] == 2
    assert stats["advice_target"] == 2 and stats["advice_all"] == 3
    trace["lost"] += 1
    with pytest.raises(ValueError, match="lost advice"):
        report.advice_stats(r, pp)


def test_file_advice_separates_requested_pages_from_kvm_completion():
    cold = import_module("improvements.standard-kvm.scripts.report")
    event = dict(index=1, generation=3, offset=0, length=32*4096, skip=0,
                 file_bytes=32*4096, file_ns=15, submitted=16*4096, failed=False, op=6)
    row = dict(advice_trace=dict(events=[event, event, dict(event, generation=4)]))
    pages = {(1, 3, i*4096) for i in range(30)}
    result = cold.file_window(row, pages, "near")
    assert result == dict(file_calls=2, file_requested_B=64*4096, file_ns=30,
                          scan_pages=30, outside_scan=2, repeat_pages=32)
    with pytest.raises(ValueError, match="file advice"):
        cold.file_window(row, pages, "file")
