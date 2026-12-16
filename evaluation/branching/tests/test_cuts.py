"""Verify cut extraction from synthetic receipts and real LSMT record layouts."""
from hashlib import sha256
from struct import pack_into

import pytest

from evaluation.ablation.analysis.hf_memory import _memory_layout
from evaluation.branching.cuts import cut_rows
from evaluation.rollout.tests.test_hf_memory import PAGE, layer


def test_split_zero_must_cover_one_contiguous_guest_page():
    zero = 1 << 55
    assert _memory_layout(layer([(0, 3, zero), (3, 5, zero), (16, 8, 8)]))[1] == 1
    with pytest.raises(ValueError, match="partial ZERO"):
        _memory_layout(layer([(0, 3, zero), (11, 5, zero), (16, 8, 8)]))


def receipt(path, memory_mib):
    data = layer([(0, 8, 1 << 55), (16, 3, 8), (19, 5, 11)])
    pack_into("<Q", data, 3 * PAGE + 48, memory_mib << 20)
    digest = sha256(data).hexdigest()
    folder = path / "service/snapshot-store/repository/managed-layers"
    folder.mkdir(parents=True)
    (folder / f"sha256_{digest}.overlaybd.commit").write_bytes(data)

    def retire(vm, start):
        return dict(kind="RETIRE", sandbox_id=vm, start_ns=start, end_ns=start + 5, elapsed_ns=5)

    def fork(vm, branch, start):
        return dict(kind="FORK", sandbox_id=vm, event_id=f"e-{vm}", group_id="g0", branch_id=branch,
                    snapshot_id="snap", parent_turn_id=2, parent_branch_id="g0-r1", ram_backing={"diskseq": 9},
                    vm_queue_ns=1, start_ns=start, end_ns=start + 4)

    save = dict(kind="SNAPSHOT", branch_id="g0-r1", sandbox_id="old", event_id="e1", turn_id=2,
                snapshot_id="snap", checkpoint_id="cp", start_ns=1, end_ns=14, create_ns=5,
                checkpoint_pause_ns=3, parent_retire=retire("old", 9), parent_restore=fork("trunk", "g0-r1", 15),
                ram_layers=[dict(digest=f"sha256:{digest}", size=len(data))])
    tool = dict(kind="TOOL", branch_id="g0-r1", group_id="g0", event_id="e2", start_ns=20, end_ns=22,
                elapsed_ns=2, root_io_before=dict(diskseq=4, read_sectors=2, write_sectors=0),
                root_io_after=dict(diskseq=4, read_sectors=6, write_sectors=3))
    events = [save, tool, retire("trunk", 30), fork("child", "g0-r2", 37),
              dict(kind="VERIFY", branch_id="g0-r2", group_id="g0", start_ns=42), retire("child", 44)]
    lifecycle = [dict(operation="fork", sandbox_id=sid, snapshot_id="snap", restore_request_ns=2,
                      reconnect_ns=1, executable_ready_ns=3) for sid in ("trunk", "child")]
    return dict(status="PASS", parent_policy="restore", memory_mib=memory_mib, variant="A", run_id="run",
                events_sha256="hash", runtime=str(path), physical_restores=2, events=events, lifecycle=lifecycle)


@pytest.mark.parametrize("memory_mib", [8192, 16384])
def test_sparse_zero_and_missing_terminal_tool_use_separate_columns(tmp_path, memory_mib):
    result = receipt(tmp_path, memory_mib)
    row, = cut_rows(result)
    assert row["zero_record_pages"] == row["payload_pages"] == row["zero_payload_pages"] == 1
    assert row["payload_bytes"] == PAGE and row["ram_layer_bytes"] == 4 * PAGE
    assert row["handoff_ns"] is None and row["parent_exit_ns"] == 5
    assert row["first_tool_events"] == "e2|" and row["first_tool_end_ns"] == "22|"
    assert row["restore_to_first_tool_ns"] == "7|" and row["executable_ready_ns"] == "3|3"
    assert row["first_tool_root_read_bytes"] == "2048|" and row["first_tool_root_write_bytes"] == "1536|"
    result["memory_mib"] = 16384 if memory_mib == 8192 else 8192
    with pytest.raises(ValueError, match="wrong RAM layer"):
        cut_rows(result)


def test_reject_restore_before_parent_exit_and_mixed_vm_counters(tmp_path):
    result = receipt(tmp_path, 8192)
    result["events"][0]["parent_retire"]["end_ns"] = 16
    with pytest.raises(ValueError, match="before parent exit"):
        cut_rows(result)
    result["events"][0]["parent_retire"]["end_ns"] = 14
    result["events"][1]["root_io_after"]["diskseq"] += 1
    with pytest.raises(ValueError, match="disk boundary"):
        cut_rows(result)


def test_lossless_storage_excludes_shared_files_and_rechecks_digest(tmp_path):
    from evaluation.branching.setup.storage import LAYERS, compress
    result = receipt(tmp_path, 8192)
    file, = (tmp_path/LAYERS).iterdir()
    other = tmp_path/'shared'
    other.hardlink_to(file)
    with pytest.raises(ValueError, match='not a private'):
        compress(file)
    other.unlink()
    unpacked = cut_rows(result)
    assert compress(file) > 0 and not file.exists()
    assert cut_rows(result) == unpacked
    file.write_bytes(b'not the input' * 5000)
    file.with_name(file.name+'.zst').unlink()
    with pytest.raises(ValueError, match='checksum'):
        compress(file)
    assert file.is_file()


def test_archive_reserve_keeps_source_and_removes_partial_output(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from evaluation.branching.setup import storage
    receipt(tmp_path, 8192)
    file, = (tmp_path/storage.LAYERS).iterdir()
    content = file.read_bytes()
    monkeypatch.setattr(storage, 'disk_usage', lambda _: SimpleNamespace(free=storage.RESERVE))
    with pytest.raises(ValueError, match='insufficient packing reserve'):
        storage.compress(file)
    assert list(file.parent.iterdir()) == [file] and file.read_bytes() == content
