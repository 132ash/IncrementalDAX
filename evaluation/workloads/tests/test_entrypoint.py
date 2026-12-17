"""Offline routing and identity checks for the shared application workflow."""
import csv
import json
import os
from pathlib import Path
import subprocess

import pytest

from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.inputs import image_tasks, workload
from evaluation.workloads.portable import export

ROOT = GRAPHS.parents[2]
RUN = ROOT / "evaluation/run.sh"


def cli(cwd, *args):
    return subprocess.run([RUN, *args], cwd=cwd, capture_output=True, text=True,
                          env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"})


def test_frozen_inputs_match_image_preflight_and_published_digest():
    with (ROOT / "improvements/evidence/graphs.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == len(CAPS) == 3
    for row in rows:
        label = row["task"] + "-" + row["strategy"]
        graph = read_graph(GRAPHS / (label + ".json"))
        assert label in CAPS and graph["digest"] == row["digest"]
        spec = workload(row["task"])["spec"]
        assert image_tasks()[spec["task_id"]]["image"] == spec["image"]


def test_cli_outside_checkout_needs_no_key_for_check_or_init(tmp_path):
    result = cli(tmp_path, "check")
    assert result.returncode == 0, result.stderr
    assert all(label in result.stdout for label in CAPS)
    batch = tmp_path / "a new batch"
    assert cli(tmp_path, "init", batch).returncode == 0
    target = batch / "target.json"
    original = target.read_bytes()
    config = json.loads(original)
    assert config["optimization_build"] == "opt19-next"
    assert Path(config["runtime_root"]) == batch / "runtime"
    assert not config["drop_host_caches"] and config["require_prepared"]
    assert cli(tmp_path, "init", batch).returncode != 0
    assert cli(tmp_path, "sample", batch, "django", "patr", "4").returncode == 2
    assert cli(tmp_path, "diagnose", batch, "ruff", "fault").returncode == 2
    assert target.read_bytes() == original


def test_offline_export_does_not_replace_an_existing_graph(tmp_path):
    source = GRAPHS / "django-patr.json"
    graph = json.loads(source.read_bytes())
    graph["digest"] = "stale"
    invalid = tmp_path / "bad.json"
    invalid.write_text(json.dumps(graph))
    with pytest.raises(ValueError, match="changed graph"):
        read_graph(invalid)
    with pytest.raises(ValueError, match="changed graph"):
        export(invalid, tmp_path / "frozen")
    assert not (tmp_path / "frozen").exists()

    from evaluation.workloads.runner.engine import graph_id
    from evaluation.workloads.runner.events import identity
    feedback = dict(exit_code=0, stdout="a private result")
    op = dict(kind="TOOL", feedback=feedback, expected=identity(feedback), response="private")
    branch = dict(id="root", parent=None, save=None, ops=[op])
    sample = dict(schema=1, capacity=1, task="django", strategy="pilot", input=workload("django"),
                  waves=[dict(paths=[branch], release=[])])
    sample["digest"] = graph_id(sample)
    raw = tmp_path / "sample.json"
    raw.write_text(json.dumps(sample))
    export(raw, tmp_path / "frozen")
    published = tmp_path / "frozen/django-pilot.json"
    original = published.read_bytes()
    assert b"private" not in original and read_graph(published)["digests_only"]
    with pytest.raises(FileExistsError):
        export(raw, tmp_path / "frozen")
    assert published.read_bytes() == original
