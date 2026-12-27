"""Offline reconstruction must verify all references and never replace an existing batch."""
import json
import subprocess
import sys

import pytest

from evaluation.workloads import derive
from evaluation.workloads.runner.policy import GRAPHS


NAMES = ("django-bpo", "ruff-tvcache", "xarray-patr", "xarray-tvcache")


def test_derive_command(tmp_path):
    target = tmp_path / "new"
    result = subprocess.run([sys.executable, "-B", "-m", "evaluation.workloads.derive", target],
                            check=True, capture_output=True, text=True)
    assert sorted(target.iterdir()) == [target / f"{name}.json" for name in NAMES]
    for name in NAMES:
        data = (target / f"{name}.json").read_bytes()
        assert data == (GRAPHS / f"{name}.json").read_bytes()
        assert f"{name} {json.loads(data)['digest']}" in result.stdout.splitlines()
    with pytest.raises(FileExistsError):
        derive.export(target)


def test_drift_is_rejected_before_writing_the_first_graph(tmp_path, monkeypatch):
    for name in NAMES:
        file = f"{name}.json"
        data = (GRAPHS / file).read_bytes()
        (tmp_path / file).write_bytes(data if name != NAMES[-1] else data.rstrip())
    monkeypatch.setattr(derive, "GRAPHS", tmp_path)
    with pytest.raises(ValueError, match="changed frozen graph xarray-tvcache"):
        derive.export(tmp_path / "out")
    assert not (tmp_path / "out").exists()
