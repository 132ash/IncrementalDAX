"""Check the published command and receipts directly, without rebuilding a prior graph."""
from pathlib import Path
import subprocess

from evaluation.workloads.common.graphs import corpus
from evaluation.workloads.common.replay.asi_summary import observations
from evaluation.workloads.tasks.xarray import pipeline


def test_bounded_search_and_receipts():
    rows = corpus.trajectory("xarray")
    op, = [r for r in rows if r["branch"] == "b0p2" and r["step"] == 9]
    command = op["command"]
    subprocess.run(["bash", "-n", "-c", command], check=True)
    assert "find /opt/miniconda3/envs /opt/miniconda3/lib /root /tmp -maxdepth 7 " in command
    assert "find /opt /root /tmp -maxdepth 5 " in command
    assert "find / " not in command and "grep -R -n -C 2" in command
    assert pipeline.applies(corpus.verify("xarray")["digest"])
    assert not pipeline.applies(pipeline.GRAPH)
    for row in observations(Path(__file__).resolve().parents[1]):
        assert row["calls"] == "64" and row["ends"] == row["passed"] == "5" and row["saves"] == "1"
