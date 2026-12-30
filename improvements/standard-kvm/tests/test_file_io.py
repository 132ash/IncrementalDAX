"""Offline checks for the regular-file workload and its evidence."""

import json
import random
import subprocess
from collections import Counter
from hashlib import sha256
from importlib import import_module
from io import BytesIO
from pathlib import Path

import pytest

from evaluation.checkpoint.probes.stream import RECORD
from evaluation.checkpoint.files import account, guest, layout, pmem
from evaluation.checkpoint.files.refault import ORDERS, page_order
from evaluation.checkpoint.files.run import scenario
from evaluation.workloads.runner.engine import graph_id, validate

analysis = import_module("improvements.standard-kvm.scripts.file_io")
real = import_module("improvements.standard-kvm.scripts.file_workloads")
HERE = Path(__file__).resolve().parents[1]
RUN = HERE.parents[1] / "evaluation/run.sh"
P = 4096
M = 1 << 20


@pytest.mark.parametrize(
    "phase,arm,depth",
    [
        ("gate", "C", 3),
        ("main", "C", 2),
        ("holes", "C", 2),
        ("small", "M", 2),
        ("small", "S", 2),
        ("coverage", "C", 1),
    ],
)
def test_snapshots_released_and_parents_precede_children(phase, arm, depth):
    files, jobs, waves = scenario(phase, arm)
    graph = dict(
        schema=1,
        strategy="file-io",
        files=files,
        jobs=jobs,
        waves=waves,
        capacity=max(len(w["paths"]) for w in waves),
    )
    graph["digest"] = graph_id(graph)
    assert validate(graph) == depth
    if phase == "main":
        assert graph["files"] == {"dense": ("make", 512)}
        assert [p["parent"] for p in waves[2]["paths"]] == ["writer", "writer"]
        assert waves[-1]["paths"][0]["parent"] == "base"
        assert not any(p["ops"] for wave in waves for p in wave["paths"])


def test_cli_rejects_crossed_controls_and_invalid_labels(tmp_path):
    with pytest.raises(ValueError):
        scenario("main", "M")
    (tmp_path / "target.json").write_text("{}")
    (tmp_path / "fixture").touch(mode=0o700)
    for args in (
        ("file-io", "main", "M", "once"),
        ("file-io", "gate", "C", "../else"),
        ("file-pmem", "one", "page-128"),
        ("file-build",),
    ):
        assert (
            subprocess.run(
                [RUN, args[0], tmp_path, *args[1:]], capture_output=True, cwd=tmp_path
            ).returncode
            == 2
        )


def test_read_write_requeue_zero_and_failed_completion():
    def row(tag, size=P, status=0):
        return tag, 80, size, int(tag == "Q"), 0, status

    stats, writes, reads = account.requests(
        [
            row("Q"),
            row("J"),
            row("Q"),
            row("K"),
            row("K", 0),
            row("q"),
            row("j"),
            row("q"),
            row("k"),
            row("K", P, 1),
            row("!", 0),
            row("=", 0),
        ],
        {10},
    )
    assert writes == reads == Counter({10: 1})
    assert stats["file_read_B"] == stats["file_write_B"] == P
    assert stats["write_balance_B"] == stats["read_balance_B"] == 0
    assert stats["errors"] == stats["empty_completions"] == stats["flushed"] == 1
    assert stats["fua"] == 2 and stats["completion_sizes"] == "4096x1"
    with pytest.raises(ValueError):
        account.requests([row("K", 512)], {10})


def test_reused_slot_needs_versioned_demand_and_stable_nonzero_frames():
    binding = dict(slot=2, kind=0, binding=4, generation=1, length=2 * P, offset=8 * P, identity=[2, 3])
    run = [[0, 2, 40, 2, 0]]
    old = account.pages(run, [binding])
    new = account.pages(run, [dict(binding, generation=2)])
    left = account.demand([("D", 8 * P, 2 * P, 4, 2, 1)])
    right = account.demand([("D", 8 * P, P, 4, 1, 1), ("D", 9 * P, P, 4, 2, 1)])
    keys = {entry[1]: (17, 17) for entry in new}
    got = account.classify(old, new, range(2), left, right, keys)
    assert got["same_lba"] == 2 and got["same_source"] == 0 and got["shared"] == 1
    assert account.classify(old, new, [1], left, right, {new[1][1]: (1, 2)})["different"] == 1
    with pytest.raises(ValueError):
        account.classify(old, new, [1], left, right, {new[1][1]: (0, 0)})
    with pytest.raises(ValueError):
        account.pages(run, [binding, binding])
    with pytest.raises(ValueError):
        account.pages([[0, 2, 40, 2, P]], [binding])


def test_layout_checks_all_sectors_and_holes():
    class Root:
        bindings = {0: {"length": 2 * P}}

        def inode(self, *_):
            return 2 * P, [(0, 2, 11)]

        def sector(self, sector):
            return (0, (sector - 88) * 512)

    info = dict(ino=1, gen=2, size=2 * P, blocks=16)
    root = Root()
    assert layout.spans(root, info, "make") == [[0, 2, 11, 0, 0]]
    root.sector = lambda n: None if n == 95 else (0, (n - 88) * 512)
    with pytest.raises(ValueError, match="mixed"):
        layout.spans(root, info, "make")
    with pytest.raises(ValueError, match="allocated"):
        layout.spans(root, info, "hole")


def test_coverage_uses_actual_source_alignment():
    runs = [[0, 32768, 10, 0, P]]
    chosen = layout.placement(runs)
    assert len(chosen["dispersed"]) == len(chosen["compact"]) == 128
    assert chosen["dispersed"][:4] == [0, 1, 511, 512]
    assert chosen["spread"] == chosen["dense"] == chosen["scan"]


def test_monotonic_time_origin_and_shifted_write():
    save = dict(create_start_ns=12340, create_ns=100)
    assert analysis.time_to_save(12000, 10, 330, save, 450) == 330
    with pytest.raises(ValueError):
        analysis.time_to_save(0, 10, 330, save, 450)
    op = dict(size=4 * M, action="shift", bytes=2 * M, calls=2)
    analysis.check_writes(op, [(M + 1, M), (2 * M + 1, M)])
    with pytest.raises(ValueError):
        analysis.check_writes(op, [(M, M), (2 * M, M)])


def test_pmem_rejects_trace_loss_and_mismatched_read():
    refs = {("f128", "base"): {"hashes": ["a", "b", "c"]}}
    log = "BIOS" + "".join(
        f"IO SAMPLE {step} 0.1 2 3 4 5\n" for step in ("initial", "device", "mount", "after")
    )
    log += """IO DEVICE 4194304 1
2147483648
30 1 259:0 / /lower ro,relatime - ext4 /dev/pmem0 ro,norecovery,dax=always
{"hashes":["a","b","c"],"mode":416}
IO TRACE
register_pages: 1
tracing_mark_write: start
direct_io: (probe) bytes=134217728
tracing_mark_write: stop
overrun: 0
IO END
IO SUCCESS
"""
    assert pmem.parse(log, 2, "read", 128, refs)["registration"] == 1
    for before, after in (("overrun: 0", "overrun: 1"), ("134217728", "1"), ("dax=always", "dax=never")):
        with pytest.raises(ValueError):
            pmem.parse(log.replace(before, after), 2, "read", 128, refs)


def test_real_runs_stop_at_command_truncation_and_seek():
    raw = b"".join(
        RECORD.pack(off, n, 33, 2, 0, ord(tag))
        for tag, off, n in [
            ("N", 0, 0),
            ("W", 0, P),
            ("W", P, P),
            ("W", 2 * P, P),
            ("T", 0, 0),
            ("W", P, P),
            ("W", 5 * P, P),
        ]
    )
    meta = dict(
        start=100,
        end=107,
        sha256=sha256(raw).hexdigest(),
        ops=[dict(start=101, end=103, kind="TOOL"), dict(start=103, end=107, kind="VERIFY")],
    )
    expected = dict(
        sha256=meta["sha256"], tool_bytes=2 * P, score_bytes=0, verify_bytes=3 * P, artifact_bytes=0
    )
    stats = real.scan(BytesIO(raw), meta, expected)
    assert stats["max_run_B"] == 2 * P and stats["max_truncated_B"] == P and stats["forward_gaps"] == 2


@pytest.fixture(scope="module")
def file_fixture(tmp_path_factory):
    binary = tmp_path_factory.mktemp("file-io") / "fixture"
    subprocess.run(["gcc", "-O2", "-Wall", "-Werror", Path(guest.__file__).with_name("fixture.c"),
                    "-lcrypto", "-o", binary], check=True)
    return binary


def test_fixture_data_and_offset(tmp_path, file_fixture):
    binary = file_fixture
    refs = guest.reference(
        binary, tmp_path, {"f": ("make", 4)}, {"f": ["partial", "page", "random", "shift"]}, 4, False
    )
    buf = tmp_path / "buf"
    subprocess.run([binary, "buffer", buf, "4"], check=True)
    for op in ("partial", "page", "random", "shift"):
        f = tmp_path / op
        subprocess.run([binary, "make", f, "4"], check=True)
        subprocess.run([binary, op, f, "4", buf], check=True, capture_output=True)
        data = json.loads(subprocess.check_output([binary, "read", f, "4"]))
        assert data["hashes"] == refs["f", op]["hashes"] and data["mode"] == 0o640


def test_time_orders(tmp_path, file_fixture):
    binary = file_fixture
    ref = guest.reference(binary, tmp_path, {"tiny": ("make", 4)}, {"tiny": ["page"]}, 4, False)
    data, buf = tmp_path / "data", tmp_path / "buf"
    for args in (("make", data), ("buffer", buf)):
        subprocess.run([binary, *args, "4"], check=True)
    subprocess.run([binary, "page", data, "4", buf], check=True)
    for order in ORDERS:
        _, jobs, waves = scenario("time-" + order, "C")
        assert list(jobs) == ["base", "writer", "left", "right"]
        assert waves[-1]["release"] == ["writer", "base"]
        ids = list(range(1024))
        if order == "shuffle":
            random.Random(19).shuffle(ids)
        assert page_order(order) == ids
        method = "mmap" if order == "mmap" else "pread"
        r = json.loads(subprocess.check_output([binary, "timed", data, "4", method, ",".join(map(str, ids))]))
        assert r["hashes"] == ref["tiny", "page"]["hashes"]
        assert 0 < r["first_ns"] <= r["elapsed_ns"] <= r["total_ns"]
        assert bool(r["map_ns"]) == (method == "mmap")
    assert subprocess.run([binary, "timed", data, "4", "pread", "0,0"]).returncode != 0
