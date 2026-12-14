from pathlib import Path

import pytest

from common import file_sha, read_json, write_json
from fetch_public_trajectories import Client
from import_asb_registry import import_registry
from import_legacy_exp3 import import_legacy


def test_offline_fetch_never_opens_network(tmp_path, monkeypatch):
    import requests
    def unexpected(*args, **kwargs):
        raise AssertionError("network attempted in offline mode")
    monkeypatch.setattr(requests, "get", unexpected)
    client = Client(tmp_path, offline=True)
    with pytest.raises(FileNotFoundError, match="offline cache miss"):
        client.get("https://example.invalid/missing", "missing")
    path = tmp_path / "cached"
    path.write_bytes(b"unit fixture")
    assert client.get("https://example.invalid/cached", "cached", file_sha(path)) == path
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        client.get("https://example.invalid/cached", "cached", "0" * 64)


def test_imports_are_idempotent_and_preserve_new_metadata(tmp_path):
    import_registry(tmp_path)
    import_legacy(tmp_path)
    manifest_path = tmp_path / "tasks/caffe-cifar-10/manifest.json"
    manifest = read_json(manifest_path)
    manifest["resources"] = {"memory_mib": 8192, "vcpus": 4, "disk_gib_hint": 10, "basis": "unit fixture official metadata"}
    write_json(manifest_path, manifest)
    before = {str(p.relative_to(tmp_path)): file_sha(p) for p in tmp_path.rglob("*") if p.is_file()}
    import_registry(tmp_path)
    import_legacy(tmp_path)
    after = {str(p.relative_to(tmp_path)): file_sha(p) for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after
