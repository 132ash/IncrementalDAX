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
