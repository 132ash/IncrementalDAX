"""Exercise the guest I/O line protocol and receipt reducer without KVM."""
import asyncio
import csv
import json
from types import SimpleNamespace

import pytest

from evaluation.checkpoint import io_probe as io


def window(generation=1):
    return f"""cut {generation} 0 2 0 20 91 1 0 0 0 0 1 0 0 0 0
phase before 1000 3 0 0 1 1 100 100 1 100 100 0 0 0 0
rq before file 1 4096 4096 0 1 0 0 0 0 0 0 0 0 0 0 1 80 80 1 120 120 1 4096 4096 0 1 0 0 0 0
phase drain 20 2 1 1 0 1 20 20 1 20 20 0 0 0 0
call drain freeze_super 1 420 420
phase sync 300 2 0 0 0 2 180 210 2 180 210 1 0 1 3
call sync sync_filesystem 1 300 300
call sync sync_inodes_sb 1 200 200
rq sync journal 1 4096 4096 0 1 0 0 0 0 1 0 0 0 0 0 1 12 12 1 80 80 1 4096 4096 0 1 0 0 0 0
rq sync file 1 32768 32768 0 0 0 1 0 0 0 0 0 0 0 0 1 8 8 1 130 130 1 32768 32768 0 0 0 1 0 0
phase finish 100 0 0 0 0 1 10 10 0 0 0 0 0 0 0
rq finish flush 1 0 0 1 0 0 0 0 0 0 1 0 0 0 0 0 0 0 1 10 10 1 0 0 1 0 0 0 0 0
phase frozen 5000 0 0 0 0 0 0 0 0 0 0 0 0 0 0
phase thaw 40 0 0 0 0 1 30 30 1 30 30 0 0 0 0
rq thaw unknown_write 1 512 512 0 1 0 0 0 0 0 0 0 0 0 0 1 3 3 1 30 30 1 512 512 0 1 0 0 0 0"""


def test_intervals_and_issue_attribution():
    cut, stages, requests, calls = io.tables("ruff/W", "trunk2", io.parse(window(2)))
    assert cut["freeze_elapsed_ns"] == 420
    assert cut["freeze_dirty_pages"] == 2 and cut["freeze_wb_pages"] == 1
    assert cut["freeze_write_bytes"] == 4096 + 32768
    assert cut["freeze_write_busy_ns"] == 200
    assert cut["freeze_write_depth_ns"] == 230
    assert cut["freeze_write_service_ns"] == 210
    assert cut["freeze_flushes"] == 1 and cut["zero_no_issue"] == 1
    assert stages[2]["mean_depth"] == pytest.approx(0.7)
    assert stages[-1]["unknown_write_bytes"] == 512
    assert all(row["generation"] == 2 for row in stages + requests + calls)
    assert all(row["function"] != "ext4_sync_file" for row in calls)


@pytest.mark.parametrize("broken", [
    window(0),
    window().replace("cut ", "oops "),
    window().replace("91 1", "-1 1"),
    window().replace("2 1 1 0 1", "2 1 0 0 1"),
    window().replace("4096 4096 0 1", "4096 4096 0 2"),
    window().replace("1 130 130", "0 0 0"),
    window().replace("1 8 8 1", "1 8 9 1"),
    window() + "\ncall sync sync_inodes_sb 1 200 200",
    window()[:-5],
])
def test_corrupt_record_rejected(broken):
    with pytest.raises(ValueError):
        io.parse(broken)


def test_missing_write_time_and_requeue():
    text = window().replace("20 91", "0 -1").replace(
        "rq sync file 1 32768 32768 0 0 0 1 0 0 0 0 0 0 0 0",
        "rq sync file 2 65536 32768 0 0 0 2 0 0 0 0 0 0 0 1")
    summary, *_ = io.tables("django/W", "g0r2", io.parse(text))
    assert summary["last_copy_to_freeze_ns"] is None
    assert summary["requeued"] == 1 and summary["freeze_write_completed"] == 2
    assert summary["freeze_write_bytes"] == 65536 + 4096
    assert summary["freeze_write_completed_bytes"] == 32768 + 4096
    assert summary["freeze_write_completed_over_16_to_64k"] == 1
    assert summary["freeze_completed_file_bytes"] == 32768


def test_completed_histogram_must_be_a_subset_of_attempts():
    broken = window().replace("1 130 130 1 32768 32768 0 0 0 1",
                              "1 130 130 1 32768 32768 0 1 0 0")
    with pytest.raises(ValueError, match="request counters"):
        io.parse(broken)


def test_observer_uses_one_load_and_reads_done_window():
    commands = []

    async def command(*args, **kwargs):
        commands.append(args)
        if args[0] == "exec":
            return {"stdout": window(2) if args[-1] == io.PROC else "loaded\n"}

    p = SimpleNamespace(sid="vm", b=SimpleNamespace(command=command))
    asyncio.run(io.load(p))
    assert asyncio.run(io.read(p))["generation"] == 2
    assert commands[0] == ("upload", "vm", io.MODULE, io.GUEST)
    assert commands[2] == ("exec", "vm", "--", "cat", io.PROC)


def test_two_receipts_and_stale_generation(tmp_path):
    root, dest = tmp_path / "runs", tmp_path / "tables"
    capture = dict(previous_upper=dict(data=dict(bytes=4096 * 3), index=dict(bytes=4112)),
                   stages=dict(freeze_ioctl_ns=430), freeze_start=2048, freeze_end=6144,
                   block_index=dict(build=dict(written_bytes=128)))
    for app, branches in (("ruff", ("trunk1", "trunk2")), ("django", ("g0r2", "g1r2"))):
        path = root / "diagnostic" / app / "W" / "result.json"
        path.parent.mkdir(parents=True)
        receipt = dict(status="PASS", service_cleanup={"verified": True},
                       events=[dict(kind="SNAPSHOT", branch_id=b, dax={"capture": capture})
                               for b in branches],
                       next_io={b: io.parse(window(i)) for i, b in enumerate(branches, 1)})
        path.write_text(json.dumps(receipt))
    (root / "result.json").write_text("{}")
    io.export(root, dest)
    with (dest / "next_io.csv").open() as f:
        cuts = list(csv.DictReader(f))
    assert len(cuts) == 4 and {row["generation"] for row in cuts} == {"1", "2"}
    assert {row["case"] for row in cuts} == {"diagnostic/ruff/W", "diagnostic/django/W"}
    assert cuts[0]["upper_data_bytes"] == "8192" and cuts[0]["upper_index_records"] == "1"
    assert cuts[0]["native_freeze_write_bytes"] == "4096"
    assert cuts[0]["block_index_build_bytes"] == "128"
    assert len((dest / "next_phases.csv").read_text().splitlines()) == 1 + 4 * 6
    assert len((dest / "next_requests.csv").read_text().splitlines()) == 1 + 4 * 5
    assert len((dest / "next_calls.csv").read_text().splitlines()) == 1 + 4 * 3
    receipt["next_io"]["g1r2"] = io.parse(window(1))
    path.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="stale"):
        io.export(root, dest)


def test_block_stats_are_optional_and_validate_against_completed_bytes():
    header = "blocks 1 16 10 7 3 2 1 0 0 512 1 9"
    values = window().replace("\nphase before", f"\n{header}\nphase before")
    assert io.parse(values)["blocks"]["unique_blocks"] == 7
    assert "blocks" not in io.parse(window())
    with pytest.raises(ValueError, match="successful blocks"):
        io.parse(values.replace("512 1 9", "1024 1 9"))
    with pytest.raises(ValueError, match="generation"):
        io.parse(values.replace("blocks 1", "blocks 2"))
    with pytest.raises(ValueError, match="block map"):
        io.parse(values.replace("10 7 3", "10 8 3"))


@pytest.mark.parametrize(("generation", "expected"), [
    (1, ["before", "freeze", "both", "unknown"]),
    (2, ["freeze", "before", "unknown", "both"]),
])
def test_guest_block_map_does_not_inherit_prior_writes(tmp_path, monkeypatch, generation, expected):
    import subprocess
    import sys

    state = tmp_path / "state"
    bits = tmp_path / "map"
    state.write_text(f"cut {generation}\nblocks {generation} 4 4 3 1 1 1 0 0 0 2 2\n")
    bits.write_bytes(bytes([1 | 2 << 2, 2 | 1 << 2, 3, 3 << 2]))

    async def guest(_, *args):
        command = args[-1].replace(io.PROC, str(state)).replace("/proc/opt19_next_blocks", str(bits))
        return subprocess.check_output([sys.executable, "-IBS", "-c", command], text=True).strip()

    monkeypatch.setattr(io, "_guest", guest)
    pages = [dict(sector=i * 8) for i in range(4)] + [dict(sector=None), dict(sector=32),
              dict(sector=7), dict(sector=None, source_sector=0)]
    stats = asyncio.run(io.read_blocks(None, pages))
    assert [row["block_phase"] for row in pages] == expected + ["unknown"] * 3 + expected[:1]
    assert stats["generation"] == generation
    assert stats["sample_unknown"] == 4 and stats["no_sector"] == 1
    assert asyncio.run(io.read_blocks(None, []))["sample_pages"] == 0
