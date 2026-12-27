"""Check guided families at the command boundary and against small local oracles."""
from hashlib import sha256
import json
import shlex
import sqlite3
import struct

import pytest

from evaluation.workloads.runner.policy import EXPLORE_TASKS
from evaluation.workloads.tasks import agent, branch
from evaluation.workloads.tests.test_agent_tools import run


@pytest.mark.parametrize("task", EXPLORE_TASKS)
def test_domains_and_all_stage_commands(task):
    key, lo, hi = branch.domain(task)
    for stage in range(4):
        pub, values, _ = agent._spec(task, stage, "publish")
        args = {pub: values[0]}
        assert branch.command(task, stage, "publish", args) == agent.command(task, stage, "publish", args)
        for arg in (lo, hi):
            commands = set()
            for family in branch.families(task):
                assert family in branch.schema(task, stage, "solve")
                args = {key: arg, "family": family}
                solve = branch.command(task, stage, "solve", args)
                commands.add(solve)
                for cmd in (solve, branch.score(task, stage, args), branch.verify(task, stage, args)):
                    compile(shlex.split(cmd)[-1], task, "exec")
            assert len(commands) == 4
    for args in ({key: lo}, {key: lo, "family": "x'; id"},
                 {key: False, "family": family}, {key: hi+1, "family": family},
                 {key: lo, "family": family, "cmd": "id"}):
        with pytest.raises(ValueError):
            branch.command(task, 0, "solve", args)


def candidate(root, task, family, value):
    key, _, _ = branch.domain(task)
    args = {key: value, "family": family}
    run(root, branch.command(task, 0, "solve", args))
    result = int(run(root, branch.score(task, 0, args)))
    run(root, branch.verify(task, 0, args))
    return result


@pytest.mark.parametrize("task", ["c4", "maven"])
def test_contiguous_pack_boundaries_and_digests(tmp_path, task):
    corpus = task == "c4"
    unit = (1024 if corpus else 128)*1024
    path = tmp_path / ("valid-0.bin" if corpus else "mirror-0.small")
    (tmp_path / ("train-0.bin" if corpus else "mirror-0.large")).touch()
    names = (str(i) for i in range(1000) if int(sha256(str(i).encode()).hexdigest(), 16) % 10 == 0)
    rows = []
    with path.open("wb") as stream:
        for i, n in enumerate((1, 1, 1, 3, 3)):
            data = bytes([i])*n*unit
            rows.append([next(names), 0, True, stream.tell(), len(data), sha256(data).hexdigest()])
            stream.write(data)
    if corpus:
        (tmp_path / "valid-0.json").write_text(json.dumps(rows))
        (tmp_path / "block-0.json").write_text("[]")
    else:
        (tmp_path / "mirror-0.json").write_text(json.dumps(dict(small_kib=512, members=rows)))
    cap = 8 if corpus else 1024
    for family, expected in (("greedy", 6), ("reverse", 1), ("balanced", 3), ("bisect", 2)):
        score = candidate(tmp_path, task, family, cap)
        if corpus:
            parts = json.loads((tmp_path / "delivery.json").read_bytes())
            assert score == min(expected, 9-expected)*unit
        else:
            parts = json.loads((tmp_path / "packs.json").read_bytes())["packs"]
            assert score == 10**9 - 2*(1 << 20) - max(expected, 9-expected)*unit
        assert [p[2] for p in parts] == [expected*unit, (9-expected)*unit]
    with path.open("r+b") as stream:
        stream.write(b"x")
    key, _, _ = branch.domain(task)
    run(tmp_path, branch.verify(task, 0, {"family": "bisect", key: cap}), reject=True)


def test_training_window_and_identical_holdout(tmp_path):
    # Distinguishable nulls reveal which rows were actually sampled.
    rows = [json.dumps({str(j): None if j == i else 1 for j in range(17)})+"\n" for i in range(17)]
    stream = "".join(rows)
    (tmp_path / "catalog-0.jsonl").write_text(stream)
    (tmp_path / "catalog-0.json").write_text(json.dumps(dict(
        size=len(stream), tables=[["t", 0, 16, len(stream)-len(rows[-1]), 1]])))
    for family, positions in (("head", [0, 1, 2, 3]), ("stride", [0, 5, 10, 15]),
                              ("edges", [0, 1, 14, 15]), ("geometric", [0, 2, 7, 15])):
        assert candidate(tmp_path, "retail", family, 4) == 10**9 - 100000 - 4
        plan = json.loads((tmp_path / "constraints.json").read_bytes())
        assert set(range(17)) - set(map(int, plan["schema"]["t"])) == set(positions)


def test_ratings_and_score(tmp_path):
    with sqlite3.connect(tmp_path / "league-0.sqlite") as db:
        db.execute("CREATE TABLE starts(test, game, player, side, margin)")
        db.executemany("INSERT INTO starts VALUES (?,?,?,?,?)",
                       [(test, test, p, 1, 3) for test in (0, 1) for p in range(11)])
    for family, expected in (("margin", 1), ("wins", 0), ("capped", 0), ("venue", 1)):
        assert candidate(tmp_path, "sqlite", family, 4) == expected


def test_calibration_partial_row_block(tmp_path):
    pytest.importorskip("numpy")
    matrix = struct.pack("<85f", *range(-20, 65))
    (tmp_path / "weights-0.bin").write_bytes(matrix)
    (tmp_path / "weights-0.json").write_text(json.dumps({
        "position_embeddings.weight": [0, [17, 5], sha256(matrix).hexdigest()]}))
    errors = set()
    for family, count in (("row", 17), ("column", 5), ("tensor", 1), ("block", 2)):
        errors.add(candidate(tmp_path, "hf", family, 9750))
        assert (tmp_path / "scales.bin").stat().st_size == 4*count
    assert len(errors) == 4


def test_fingerprint_overlap_and_partial_chunk(tmp_path):
    pytest.importorskip("numpy")
    docs = [bytes(range(73)), b"x"*73]
    (tmp_path / "sft-0.txt").write_bytes(b"".join(docs))
    (tmp_path / "sft-0.json").write_text(json.dumps(dict(
        records=[[0, 73, 0], [73, 73, 58*12]], probes=[[0, 1, docs[0].decode()]])))
    with (tmp_path / "sft-0.idx").open("wb") as index:
        for doc in docs:
            pairs = []
            for pos in range(58):
                left, right = struct.unpack_from("<QQ", doc, pos)
                pairs.append(((left*0x9e3779b97f4a7c15 ^ right) % 2**64, pos))
            keys, offsets = zip(*sorted(pairs))
            index.write(struct.pack("<58Q58I", *keys, *offsets))
    for family, count in (("chunks", 4), ("overlap", 8), ("sparse", 2), ("dense", 15)):
        assert candidate(tmp_path, "tokens", family, 50) == 2
        plan = json.loads((tmp_path / "retrieval.json").read_bytes())
        assert plan["results"] == [[0, 0, 1, count, count, 1], [0, 1, 0, 0, count, 0]]
