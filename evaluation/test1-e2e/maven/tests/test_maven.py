"""Exercise the offline entry and the public tables without KVM or root."""
from importlib import import_module
from pathlib import Path
import shutil
import subprocess

import pytest

verify = import_module("evaluation.test1-e2e.maven.scripts.verify")
summarize = import_module("evaluation.test1-e2e.maven.scripts.summarize")
RUN = Path(__file__).resolve().parents[3] / "run.sh"


def test_public_entry_from_outside_the_repository(tmp_path):
    result = subprocess.run([RUN, "e2e", "verify"], cwd=tmp_path, text=True, capture_output=True, check=True)
    assert "18 graph and 54 solo timings" in result.stdout
    assert "peak I/D" in result.stdout
    named = subprocess.run([RUN, "e2e", "verify", "maven"], cwd=tmp_path, text=True,
                           capture_output=True, check=True)
    assert named.stdout == result.stdout and "tdBcsxQa" in named.stdout
    rejected = subprocess.run([RUN, "e2e", "verify", "unknown"], cwd=tmp_path, capture_output=True)
    assert rejected.returncode == 2 and not rejected.stdout
    for args in (["relative", "prepare", "maven"], [tmp_path, "run"], [tmp_path, "prepare", "maven-fork"]):
        assert subprocess.run([RUN, "e2e", *args], cwd=tmp_path, capture_output=True).returncode == 2


def test_changed_cost_is_rejected(tmp_path):
    folder = tmp_path / "results"
    shutil.copytree(verify.DATA, folder)
    with (folder / "cost.csv").open("a") as stream:
        stream.write("unexpected\n")
    with pytest.raises(ValueError, match="checksums"):
        verify.verify(folder)


def test_mixed_cache_tables_are_rejected(tmp_path):
    cache = verify.BATCH / "cache"
    out = tmp_path / "cache"
    shutil.copytree(cache, out)
    shutil.copyfile(verify.DATA / "cost.csv", out / "cost.csv")
    with pytest.raises(ValueError, match="cache tables"):
        verify.check_tables(out, cache)


def test_three_way_comparison_uses_d_point_and_does_not_pool_runs():
    def row(point, baseline, gain, subset="all"):
        return dict(graph="g", cut="graph", subset=subset, baseline=baseline, status="paired",
                    point=point, progress=str(point), scope="intersection", G_mib=gain)

    rows = [row(1, "D", 5), row(1, "S", 42), row(2, "D", 6), row(2, "S", 2),
            row(1, "D", 4, "after_clear_mapped"), row(2, "D", 3, "after_clear_mapped")]
    assert list(summarize.same_point(rows)) == [rows[2], rows[3], rows[5]]
