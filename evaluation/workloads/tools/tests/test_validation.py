import copy
from pathlib import Path

import pytest

from common import MAX_BYTES, ROOT, check_size, inside, read_json, status_for, write_bytes
from export_compat import check_export
from validate_workloads import schema_check


@pytest.mark.parametrize("count,status", [(0, "fetch_pending_network"), (1, "single_public_trace_only"),
    (2, "public_multi_partial"), (7, "public_multi_partial"), (8, "public_multi_complete")])
def test_status_cannot_inflate_counts(count, status):
    assert status_for(count) == status


def test_size_limit_rejects_exact_boundary_and_one_mib(tmp_path):
    for size in (MAX_BYTES, 1024 * 1024):
        with pytest.raises(ValueError, match="smaller"):
            write_bytes(tmp_path / "large.jsonl", b"x" * size)
    path = tmp_path / "already-large"
    path.write_bytes(b"x" * MAX_BYTES)
    with pytest.raises(ValueError):
        check_size(path)


@pytest.mark.parametrize("path", ["../outside", "/tmp/absolute"])
def test_path_traversal_is_rejected(tmp_path, path):
    with pytest.raises(ValueError, match="escapes"):
        inside(tmp_path, path)


@pytest.mark.parametrize("kind", ["synthetic", "handcrafted", "unknown"])
def test_fabricated_source_kind_rejected_by_schema(kind):
    provenance = copy.deepcopy(read_json(ROOT / "tasks/pydata__xarray-6992/provenance.json"))
    provenance["trajectories"][0]["source_kind"] = kind
    with pytest.raises(ValueError, match="schema"):
        schema_check(ROOT, "provenance", provenance)


def test_unknown_manifest_fields_rejected():
    manifest = read_json(ROOT / "tasks/pydata__xarray-6992/manifest.json")
    manifest["invented_field"] = True
    with pytest.raises(ValueError, match="schema"):
        schema_check(ROOT, "manifest", manifest)


def test_real_compatibility_consumers_and_byte_identity():
    result = check_export()
    assert result["legacy_tasks"] == 3
    assert result["asb_configs"] == 14
    assert result["byte_identical_actions_tsv"] == 47


def test_even_rehashed_invented_commands_fail_raw_reparse(tmp_path):
    import json
    from build_topologies import build_task
    from common import file_sha, refresh_registry, sequence_sha, write_json, write_jsonl, read_jsonl
    from fetch_public_trajectories import Client, admit
    from validate_workloads import validate_task
    task = tmp_path / "tasks/unit-fixture"
    manifest = read_json(ROOT / "tasks/pydata__xarray-6992/manifest.json")
    manifest.update(task_id=task.name, group="C", asb_config_ref=None, legacy_moti_ref=None,
                    setup_checkpoint_step=None, setup_status="not_applicable", real_trajectory_count=0,
                    legacy_trajectory_count=0, eligible_rollouts=[], recommended_primary_rollout=None)
    write_json(task / "manifest.json", manifest)
    write_json(task / "validator.json", {"task_id": task.name, "rules": {"kind": "unit_fixture"}, "setup_evidence": []})
    write_json(task / "assets.lock.json", {"task_id": task.name, "assets": []})
    write_json(task / "provenance.json", {"schema_version": "1.0", "task_id": task.name, "trajectories": [], "fetch_attempts": []})
    cache = tmp_path / "cache"
    raw = cache / ("hf/unit/fixtures/" + "a" * 40 + "/trace.jsonl")
    raw.parent.mkdir(parents=True)
    raw.write_text(json.dumps({"type": "message_end", "message": {"role": "assistant", "model": "unit-test",
        "content": [{"type": "toolCall", "name": "bash", "arguments": {"command": "pwd"}}]}}) + "\n")
    admit(task, Client(cache, offline=True), "public_hf_dataset", "unit/fixtures", "a" * 40, "trace.jsonl", "omp_v1")
    build_task(task)
    refresh_registry(tmp_path)
    assert validate_task(task, raw_cache=cache, verify_raw=True) == (1, 0)
    provenance = read_json(task / "provenance.json")
    source = provenance["trajectories"][0]
    path = task / source["normalized_path"]
    steps = read_jsonl(path)
    steps[0]["command"] = "echo invented"
    steps[0]["arguments"]["command"] = "echo invented"
    write_jsonl(path, steps)
    source.update(normalized_sha256=file_sha(path), sequence_sha256=sequence_sha(steps))
    write_json(task / "provenance.json", provenance)
    build_task(task)
    with pytest.raises(ValueError, match="cannot be reproduced"):
        validate_task(task, raw_cache=cache, verify_raw=True)
