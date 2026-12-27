"""Check exploration policies and independent rejection of corrupted results."""
from hashlib import sha256
import json
import shlex
import sqlite3
import struct
import subprocess
import sys

import pytest

from evaluation.workloads.tasks.explore import c4, hf, sqlite


def run(root, command, *, reject=False):
    argv = shlex.split(command)
    assert argv[0] == "python3"
    result = subprocess.run([sys.executable, *argv[1:]], cwd=root, capture_output=True, text=True)
    if reject:
        assert result.returncode and "AssertionError" in result.stderr
    else:
        assert result.returncode == 0 and not result.stderr, result.stderr
    return result.stdout.strip()


def test_delivery_refines_the_selected_parent_cap(tmp_path):
    valid = next(str(i) for i in range(1000) if int(sha256(str(i).encode()).hexdigest(), 16) % 10 == 0)
    for stage in (0, 1):
        (tmp_path / f"train-{stage}.bin").touch()
        rows = []
        with (tmp_path / f"valid-{stage}.bin").open("wb") as f:
            for size in ([6 << 20, 4 << 20] if stage == 0 else [512]):
                payload = b'x' * size
                h = sha256(payload).hexdigest()
                rows.append([valid, h, True, f.tell(), size, h])
                f.write(payload)
        (tmp_path / f"block-{stage}.json").write_text(json.dumps(rows))

    run(tmp_path, c4.solve(0, 0))
    assert run(tmp_path, c4.score(0, 0)) == str(4 << 20)
    run(tmp_path, c4.solve(1, 1))
    run(tmp_path, c4.score(1, 1))
    assert (tmp_path / "cap-1.txt").read_text() == "9"
    run(tmp_path, c4.verify(1, 1))
    (tmp_path / "cap-0.txt").unlink()
    run(tmp_path, c4.verify(1, 1), reject=True)


def test_lineup_prior_and_held_out_result(tmp_path):
    for n in (0, 1):
        with sqlite3.connect(tmp_path / f"league-{n}.sqlite") as db:
            db.execute("CREATE TABLE starts(test INTEGER, game INTEGER, player INTEGER, side INTEGER, margin INTEGER)")
            db.executemany("INSERT INTO starts VALUES (?,?,?,?,?)",
                           [(test, n*2+test, p, 1, 3 if not test else 1) for test in (0, 1) for p in range(11)])
    run(tmp_path, sqlite.solve(0, 1))
    assert run(tmp_path, sqlite.score(0, 1)) == "0"
    run(tmp_path, sqlite.solve(0, 0))
    assert run(tmp_path, sqlite.score(0, 0)) == "1"
    run(tmp_path, sqlite.solve(1, 0))
    assert run(tmp_path, sqlite.score(1, 0)) == "2"
    run(tmp_path, sqlite.verify(1, 0))
    path = tmp_path / "forecast.json"
    prior, report = json.loads(path.read_text())
    assert prior == 1 and report == [[1, 1, 1], [3, 1, 1]]
    report[0][1] = 0
    path.write_text(json.dumps([prior, report]))
    run(tmp_path, sqlite.verify(1, 0), reject=True)


def test_calibration_rejects_scale_or_weight_changes(tmp_path):
    pytest.importorskip("numpy")
    names = ["distilbert.embeddings.position_embeddings.weight",
             *(f"distilbert.transformer.layer.{i}.attention.q_lin.weight" for i in (0, 1))]
    data = struct.pack("<6f", 0, .1, .25, .5, -.75, 1)
    for stage, targets in enumerate((names[:1], names[1:])):
        (tmp_path / f"weights-{stage}.bin").write_bytes(data * len(targets))
        entries = {name: [i * len(data), [2, 3], sha256(data).hexdigest()] for i, name in enumerate(targets)}
        (tmp_path / f"weights-{stage}.json").write_text(json.dumps(entries))
        run(tmp_path, hf.solve(stage, 1))
        assert int(run(tmp_path, hf.score(stage, 1))) > 0
        run(tmp_path, hf.verify(stage, 1))
    old = run(tmp_path, hf.artifact())
    scales = tmp_path / "scales.bin"
    saved = scales.read_bytes()
    scales.write_bytes(bytes(len(saved)))
    assert run(tmp_path, hf.artifact()) != old
    run(tmp_path, hf.verify(1, 1), reject=True)
    scales.write_bytes(saved)
    (tmp_path / "weights-0.bin").write_bytes(bytes(len(data)))
    run(tmp_path, hf.verify(1, 1), reject=True)
