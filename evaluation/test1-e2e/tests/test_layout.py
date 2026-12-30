"""Keep task scripts separate from the shared entry and per-batch evidence."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_task_owns_scripts_and_batch_owns_tables():
    tasks = {p.name for p in (ROOT.parent / "workloads/tasks").iterdir() if p.is_dir()}
    for path in ROOT.rglob("*"):
        if "__pycache__" in path.parts or path.name.startswith("."):
            continue
        rel = path.relative_to(ROOT)
        assert not path.is_symlink(), rel
        if not path.is_file() or path.suffix == ".md" or rel == Path("run.sh"):
            continue
        parts = rel.parts
        if parts[0] == "tests" and path.suffix == ".py":
            continue
        assert parts[0] in tasks and (ROOT / parts[0] / "README.md").is_file(), rel
        if path.suffix in {".py", ".sh"}:
            assert len(parts) >= 3 and parts[1] in {"scripts", "tests"}, rel
        else:
            assert len(parts) >= 4 and parts[1] == "batches", rel
