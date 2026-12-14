"""Read historical adapter configs from their locked ASB originals."""
import shutil

import pytest

from common import REPO, ROOT, read_json, write_json
from export_compat import check_export, export
from validate_workloads import validate_task


@pytest.fixture
def task(tmp_path):
    name = "build-cython-ext"
    return shutil.copytree(ROOT / "tasks" / name, tmp_path / "tasks" / name)


@pytest.mark.parametrize("change", ["missing", "duplicate", "wrong_digest"])
def test_export_and_validation_require_unique_matching_lock(tmp_path, task, change):
    path = task / "assets.lock.json"
    assets = read_json(path)
    locks = assets["local_source_files"]
    if change == "missing":
        locks.clear()
    elif change == "duplicate":
        locks.append(locks[0])
    else:
        locks[0]["sha256"] = "0" * 64
    write_json(path, assets)
    with pytest.raises(ValueError, match="adapter config"):
        export(tmp_path, tmp_path / "out")
    with pytest.raises(ValueError, match="adapter config"):
        validate_task(task, strict=True)
    assert not (tmp_path / "out" / "asb").exists()


def test_export_uses_only_referenced_configs_and_preserves_bytes(tmp_path, task):
    for name in ("hf-model-inference", "train-fasttext"):
        shutil.copytree(ROOT / "tasks" / name, tmp_path / "tasks" / name)
    write_json(task / "compat" / "unrelated.json", {})
    mapping = export(tmp_path, tmp_path / "out")
    assert set(mapping["asb"]) == {task.name, "hf-model-inference", "train-fasttext"}
    configs = tmp_path / "out/asb/configs"
    assert {p.name for p in configs.glob("*.json")} == {
        "external-cython-light.json", "external-hf-model-inference-measured.json"}
    for path in configs.glob("*.json"):
        assert path.read_bytes() == (REPO / "evaluation/AgentSandboxBench/configs" / path.name).read_bytes()
    (configs / "external-cython-light.json").write_text("{}")
    with pytest.raises(ValueError, match="conflicting compatibility config"):
        export(tmp_path, tmp_path / "out")


def test_export_rejects_escaped_config(tmp_path, task):
    path = task / "manifest.json"
    manifest = read_json(path)
    manifest["compatibility"]["asb"]["config"] = "configs/../outside.json"
    write_json(path, manifest)
    with pytest.raises(ValueError, match="invalid ASB adapter config path"):
        export(tmp_path, tmp_path / "out")


def test_no_adapter_needs_no_asb_repository(tmp_path):
    shutil.copytree(ROOT / "tasks/SQLite_494", tmp_path / "tasks/SQLite_494")
    assert check_export(tmp_path, repo=tmp_path)["asb_configs"] == 0


def test_missing_tasks_do_not_pass_as_an_adapter_free_workspace(tmp_path):
    with pytest.raises(ValueError, match="no manifest"):
        check_export(tmp_path, repo=tmp_path)
