"""Public cost, verdict and provenance checks do not require the private host."""
import csv
from io import StringIO
import json
import shutil
import subprocess

import pytest

from evaluation.workloads.common.replay import asi_summary as summary
from evaluation.workloads.runner.metrics import dump


def test_published_observations():
    rows = [r for r in summary.collect(summary.catalog.SOURCES) if r["graph"].endswith("-bpo")]
    assert len(rows) == len({r["result_sha256"] for r in rows}) == 18
    for v, cap in summary.CAPS.items():
        arm = [r for r in rows if r["variant"] == v]
        assert len(arm) == 6 and all(int(r["cap_gib"]) == cap for r in arm)
        assert sum(int(r["calls"]) for r in arm) == 520
        assert sum(int(r["ends"]) for r in arm) == 30
        assert sum(int(r["passed"]) for r in arm) == 21
        assert sum(int(r["saves"]) for r in arm) == 11
    with pytest.raises(ValueError, match="duplicate receipt"):
        summary.collect(["pdf", "pdf"])


@pytest.mark.parametrize("file,field,bad", [
    ("cost.csv", "cap_gib", "12"), ("cost.csv", "cap_hits", "1"),
    ("cost.csv", "variant", "S"), ("cost.csv", "passed", "5"),
    ("cost.csv", "seconds", "0"), ("cost.csv", "batch", "other"),
    ("cost.csv", "digest", "foreign"), ("cost.csv", "build", "changed"),
    ("saves.csv", "cut", "trunk1"), ("saves.csv", "snapshot_ms", "1"),
    ("memory.csv", "top_branch", "foreign"), ("memory.csv", "top_index", "999"),
    ("memory.csv", "peak_gib", "nan"), ("memory.csv", "cap_gib", "12"),
])
def test_reject_mixed_tables(tmp_path, file, field, bad):
    root = tmp_path / "pdf"
    shutil.copytree(summary.E2E / "pdf", root)
    rows = summary.table(root / file)
    rows[0][field] = bad
    dump(root / file, rows)
    with pytest.raises(ValueError):
        summary.observations(root)


def test_reject_changed_source(tmp_path):
    root = tmp_path / "c4"
    shutil.copytree(summary.E2E / "c4", root)
    source = root / "source.json"
    data = json.loads(source.read_bytes())
    for field in ("sample", "si_registration", "wait", "swap_gib", "vcpu", "memory_mib"):
        source.write_text(json.dumps(dict(data, **{field: "other"})))
        with pytest.raises(ValueError):
            summary.observations(root)


def test_entry_outside_repository(tmp_path):
    run = summary.E2E.parents[1] / "run.sh"

    def cli(*args):
        return subprocess.run([run, "e2e", *args], cwd=tmp_path, capture_output=True, text=True)

    assert f"{18 + 6 * len(summary.catalog.FOLLOWUPS)} observations" in cli("verify").stdout
    for mode in ("asi-summary", "asi-memory"):
        rows = list(csv.DictReader(StringIO(cli(mode, "maven").stdout)))
        if mode == "asi-summary":
            assert list(rows[0])[3:8] == ["peak_gib", "avg_gib", "tool_mean_ms", "gib_s", "cap_gib"]
        assert [(r["variant"], r["cap_gib"]) for r in rows[:3]] == [("A", "32"), ("S", "12"), ("I", "12")]
    for task in ("tokens", "dbt", "unknown"):
        assert cli("verify", task).returncode != 0
