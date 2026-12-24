import json
from pathlib import Path
import random
import subprocess

import pytest
from evaluation.checkpoint.files import guest
from evaluation.checkpoint.files.refault import ORDERS, page_order
from evaluation.checkpoint.files.run import scenario
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.run import read_graph, GRAPHS


def test_only_frozen_probe_pairs():
    graph = read_graph(GRAPHS / "xarray-bpo.json")
    events = []
    for wave in graph["waves"]:
        for path in wave["paths"]:
            for i, op in enumerate(path["ops"]):
                ref = op.get("alternate", op)
                events.append(dict(kind=op["kind"], branch_id=path["id"], index=i,
                                   feedback_id=ref["expected"], exit_code=ref["status"]))
    verify_events(graph, dict(events=events))
    events[7]["exit_code"] = 0
    with pytest.raises(ValueError, match="feedback"):
        verify_events(graph, dict(events=events))


def test_time_orders(tmp_path):
    binary = tmp_path / "fixture"
    subprocess.run(["gcc", "-O2", "-Wall", "-Werror", Path(guest.__file__).with_name("fixture.c"),
                    "-lcrypto", "-o", binary], check=True)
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
