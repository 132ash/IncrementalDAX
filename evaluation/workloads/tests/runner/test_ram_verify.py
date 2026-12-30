import hashlib
import json

import pytest

from evaluation.workloads.runner.ram_verify import validate_audit, validate_timing, verify_layers, verify_run


def layer(directory, data):
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    path = directory / (digest.replace(":", "_") + ".overlaybd.commit")
    path.write_bytes(data)
    return {"digest": digest, "size": len(data)}, path


def save(name, chain, reused=0):
    return dict(kind="SNAPSHOT", branch_id=name, ram_layers=chain,
                timing=dict(ram_reused_bytes=reused, ram_stream_bytes=reused,
                            ram_ancestor_bytes=sum(x["size"] for x in chain[:-1]),
                            ram_rehash_bytes=0 if reused else chain[-1]["size"]))


def test_post_run_ram_verification_counts_shared_layer_once(tmp_path):
    run = tmp_path / "runtime/idax-demand/0123456789abcdef"
    directory = run / "service/snapshot-store/repository/managed-layers"
    directory.mkdir(parents=True)
    a, _ = layer(directory, b"base")
    b, _ = layer(directory, b"new")
    events = [save("first", [a], 4), save("second", [a, b])]
    result = dict(status="PASS", runtime=str(run), backend="idax-demand",
                  service_cleanup=dict(verified=True), events=events,
                  run_id="demo", graph_id="dag", build_id="build")
    report = verify_run(tmp_path, tmp_path, result)
    assert report["verified_bytes"] == 7
    assert report["cuts"][0]["reused_bytes"] == 4
    assert report["cuts"][1]["rehash_bytes"] == 3
    assert json.loads((tmp_path / "ram-verified.json").read_text()) == report
    validate_audit(result, report)
    with pytest.raises(FileExistsError):
        verify_run(tmp_path, tmp_path, result)
    with pytest.raises(ValueError, match="differs from catalog"):
        validate_audit(result, dict(report, cuts=report["cuts"][:1]))
    result["events"][1]["timing"]["ram_ancestor_bytes"] = 0
    with pytest.raises(ValueError, match="digest accounting"):
        validate_audit(result, report)


def test_post_run_ram_verification_rejects_changes_and_redirects(tmp_path):
    a, path = layer(tmp_path, b"base")
    events = [save("first", [a], 4)]
    path.write_bytes(b"swap")
    with pytest.raises(ValueError, match="digest mismatch"):
        verify_layers(tmp_path, events)
    path.write_bytes(b"cut")
    with pytest.raises(ValueError, match="invalid RAM file"):
        verify_layers(tmp_path, events)
    other = tmp_path / "copy"
    path.rename(other)
    path.symlink_to(other)
    with pytest.raises(OSError):
        verify_layers(tmp_path, events)
    a["digest"] = "../copy"
    with pytest.raises(ValueError, match="invalid RAM descriptor"):
        verify_layers(tmp_path, events)


def test_ram_publication_spans_keep_overlap_and_sync_nested(tmp_path):
    a, _ = layer(tmp_path, b"base")
    event = save("first", [a], 4)
    t = event["timing"]
    t.update(ram_zeroed_bytes=0, ram_discarded_bytes=0, ram_dirty_bytes=4096,
             ram_scan_ns=4, ram_export_ns=10, save_ns=14,
             ram_stream_hash_ns=9, ram_stream_tail_ns=2,
             ram_ancestor_ns=1, ram_rehash_ns=0, ram_store_ns=5,
             ram_publish_ns=7, ram_sync_ns=4,
             artifact_metadata_ns=2, artifact_publish_ns=9)
    validate_timing(event, stream=True)
    with pytest.raises(ValueError, match="unexpected RAM stream"):
        validate_timing(event, stream=False)
    t["ram_sync_ns"] = 6
    with pytest.raises(ValueError, match="invalid RAM publish"):
        validate_timing(event, stream=True)
