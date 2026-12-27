"""Validate the model tool boundary and exercise mixed layouts across generations."""
from hashlib import sha256
import io
import json
import shlex
import sqlite3
import struct
import subprocess
import sys
import tarfile

import pytest

from evaluation.workloads.tasks import agent


def run(root, command, *, reject=False):
    binary, *args = shlex.split(command)
    assert binary == "python3"
    result = subprocess.run([sys.executable, *args], cwd=root, capture_output=True, text=True)
    if reject:
        assert result.returncode != 0 and "AssertionError" in result.stderr
    else:
        assert result.returncode == 0 and not result.stderr, result.stderr
    return result.stdout.strip()


@pytest.mark.parametrize("task", ["c4", "sqlite", "hf", "tokens", "retail", "maven"])
def test_all_stages_and_parameter_domains(task):
    for stage in range(4):
        for kind in ("publish", "solve"):
            key, choices, _ = agent._spec(task, stage, kind)
            assert f'"{key}"' in agent.schema(task, stage, kind)
            commands = []
            for arg in choices:
                params = {key: arg}
                cmd = agent.command(task, stage, kind, params)
                commands.append(cmd)
                compile(shlex.split(cmd)[-1], task, "exec")
                if kind == "solve":
                    for op in (agent.score, agent.verify):
                        compile(shlex.split(op(task, stage, params))[-1], task, "exec")
            assert len(set(commands)) == len(choices)
            for params in (None, {}, {key: True}, {key: 0}, {key: 99999}, {key: "';exit 1"},
                           {key: float("nan")}, {key: choices[0], "command": "echo invalid"}):
                with pytest.raises(ValueError):
                    agent.command(task, stage, kind, params)
    with pytest.raises(ValueError):
        agent.command(task, 4, "solve", {})


def candidate(root, task, stage, **params):
    run(root, agent.command(task, stage, "solve", params))
    result = int(run(root, agent.score(task, stage, params)))
    run(root, agent.verify(task, stage, params))
    assert len(run(root, agent.artifact(task))) == 64
    return result


def test_mixed_c4_indexes_and_verified_bytes(tmp_path):
    names = [next(str(n) for n in range(1000)
                  if (int(sha256(str(n).encode()).hexdigest(), 16) % 10 == 0) == valid)
             for valid in (False, True)]
    for stage in range(2):
        rows = []
        for valid, file in enumerate(("train", "valid")):
            data = b"row" * (stage + 1)
            (tmp_path / f"{file}-{stage}.bin").write_bytes(data)
            h = sha256(data).hexdigest()
            rows.append([names[valid], h, bool(valid), 0, len(data), h])
        if not stage:
            (tmp_path / "valid-0.json").write_text(json.dumps([rows.pop()]))
        (tmp_path / f"block-{stage}.json").write_text(json.dumps(rows))
    assert candidate(tmp_path, "c4", 1, cap_mib=19) == 3
    (tmp_path / "valid-0.bin").write_bytes(b"bad")
    run(tmp_path, agent.verify("c4", 1, dict(cap_mib=19)), reject=True)


def test_maven_per_release_cutoffs_and_pack_limit(tmp_path):
    for stage, archive in enumerate(("java-17.0.14-zulu.tar", "m2-repo.tar")):
        with tarfile.open(tmp_path / archive, "w") as out:
            for n in (1, 192, 513):
                entry = tarfile.TarInfo("repository/com/lib" + str(n))
                entry.size = 1024 * n
                out.addfile(entry, io.BytesIO(b"x" * entry.size))
        cmd = agent.command("maven", stage, "publish", dict(small_kib=(128, 512)[stage]))
        run(tmp_path, cmd.replace("/opt/offline-cache", "."))
    candidate(tmp_path, "maven", 1, limit_kib=1234)
    packs = json.loads((tmp_path / "packs.json").read_text())["packs"]
    assert [p[2] for p in packs] == [1024, 193*1024]
    run(tmp_path, agent.verify("maven", 1, dict(limit_kib=999)), reject=True)


def test_league_prior_is_selected_by_the_model(tmp_path):
    with sqlite3.connect(tmp_path / "league-0.sqlite") as db:
        db.execute("CREATE TABLE starts(test, game, player, side, margin)")
        db.executemany("INSERT INTO starts VALUES (?,?,?,?,?)",
                       [(test, test, p, 1, 3) for test in (0, 1) for p in range(11)])
    assert candidate(tmp_path, "sqlite", 0, prior=3) == 1
    assert candidate(tmp_path, "sqlite", 0, prior=31) == 0


def test_weight_scale_and_sft_cutoff(tmp_path):
    pytest.importorskip("numpy")
    name = "distilbert.embeddings.position_embeddings.weight"
    data = struct.pack("<6f", 0, .1, .25, .5, -.75, 1)
    (tmp_path / "weights-0.bin").write_bytes(data)
    (tmp_path / "weights-0.json").write_text(json.dumps({name: [0, [3, 2], sha256(data).hexdigest()]}))
    candidate(tmp_path, "hf", 0, clip_bp=9775)
    run(tmp_path, agent.verify("hf", 0, dict(clip_bp=9700)), reject=True)
    docs = [b"A"*16, b"B"*16]
    (tmp_path / "sft-0.txt").write_bytes(b"".join(docs))
    (tmp_path / "sft-0.json").write_text(json.dumps(dict(
        records=[[0, 16, 0], [16, 16, 12]], probes=[[0, 1, "A"*16]])))
    with (tmp_path / "sft-0.idx").open("wb") as index:
        for doc in docs:
            half = int.from_bytes(doc[:8], "little")
            index.write(struct.pack("<QI", (half * 0x9e3779b97f4a7c15 ^ half) % 2**64, 0))
    assert candidate(tmp_path, "tokens", 0, cutoff=34) == 2


def test_retail_cost_and_unseen_rows(tmp_path):
    head, null = b'{"item":42}\n', b'{"item":null}\n'
    (tmp_path / "catalog-0.jsonl").write_bytes(head*8 + null*2)
    (tmp_path / "catalog-0.json").write_text(json.dumps(dict(
        size=8*len(head) + 2*len(null), tables=[["items", 0, 9, 8*len(head) + len(null), 1]])))
    assert candidate(tmp_path, "retail", 0, rows=7) == 10**9 - 100000 - 7
    assert candidate(tmp_path, "retail", 0, rows=9) == 10**9 - 9
