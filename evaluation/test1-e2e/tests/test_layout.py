"""Keep one set of current tables per task. All reviewable inputs belong to workloads."""
from evaluation.workloads.common.graphs import corpus as catalog
from evaluation.workloads.common.replay.asi_summary import E2E, TABLES
from evaluation.workloads.runner.policy import BPO_TASKS

TASKS = {"c4", "maven", "pdf", "fasttext", "xarray", "cython"}


def directories(root):
    return {p.name for p in root.iterdir() if p.is_dir() and p.name != "__pycache__"}


def test_current_publication():
    assert E2E.name == "bpo" and not TASKS.intersection(directories(E2E.parent))
    assert set(catalog.SOURCES) == TASKS == directories(E2E) - {"tests"}
    assert {catalog.task(name) for name in TASKS} == set(BPO_TASKS)
    assert directories(catalog.WORKLOADS / "tasks") == TASKS
    for section, ext in (("graphs", ".json"), ("trajectories", ".jsonl")):
        folder = catalog.WORKLOADS / section
        assert {f.name for f in (folder / "bpo").iterdir()} == {t + ext for t in TASKS}
    for name in TASKS:
        folder = E2E / name
        assert directories(folder) <= {"tests", "scripts"}
        assert {p.name for p in folder.iterdir() if p.is_file()} == {"README.md", "source.json", *TABLES}
    assert not any(p.is_symlink() or p.name == "batches" for p in E2E.rglob("*"))


def test_followup_publication():
    tasks = set(catalog.FOLLOWUPS)
    assert tasks == TASKS
    for strategy in ("patr", "tvcache"):
        root = E2E.parent / strategy
        assert tasks == directories(root) - {"tests"}
        for section, ext in (("graphs", ".json"), ("trajectories", ".jsonl")):
            folder = catalog.WORKLOADS / section / strategy
            assert {p.name for p in folder.iterdir()} == {name + ext for name in tasks}
        for name in tasks:
            assert {p.name for p in (root / name).iterdir()} == {"README.md", "source.json", *TABLES}
        assert not any(p.is_symlink() or p.name == "batches" for p in root.rglob("*"))


def test_main_table_lists_five_metrics_per_arm():
    from evaluation.workloads.common.replay import asi_summary
    index = (E2E.parent / "README.md").read_text()
    for row in asi_summary.collect(catalog.SOURCES):
        strategy = row["graph"].split("-")[-1]
        name = row["task"]
        values = [f'{float(row[k]):.3f}' for k in ("peak_gib", "avg_gib", "tool_mean_ms", "gib_s")]
        expected = " / ".join(values + [row["cap_gib"]])
        assert asi_summary.cell(row) == expected
        assert f"[{expected}]({strategy}/{name}/cost.csv)" in index
