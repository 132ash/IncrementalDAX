"""Semantic checks for the guest commands using tiny, offline release files."""
from hashlib import sha256
import json
import subprocess

from evaluation.workloads.tasks.explore import maven, retail, tokens


def run(root, command, *, reject=False):
    result = subprocess.run(command, cwd=root, shell=True, capture_output=True, text=True)
    if reject:
        assert result.returncode and "AssertionError" in result.stderr
    else:
        assert result.returncode == 0 and not result.stderr, result.stderr
    return result.stdout.strip()


def test_maven_packages_whole_members_and_checks_individual_hashes(tmp_path):
    data = b"a" * (256 * 1024)
    members = [[str(i), 420, True, i*len(data), len(data), sha256(data).hexdigest()]
               for i in range(3)]
    (tmp_path / "mirror-0.json").write_text(json.dumps(dict(center=1024, members=members)))
    (tmp_path / "mirror-0.small").write_bytes(data * 3)
    (tmp_path / "mirror-0.large").touch()
    run(tmp_path, maven.solve(0, 0))
    plan = json.loads((tmp_path / "packs.json").read_bytes())
    assert [p[2] for p in plan["packs"]] == [2 * len(data), len(data)]
    run(tmp_path, maven.verify(0, 0))
    members[0][-1] = sha256(b"changed").hexdigest()
    (tmp_path / "mirror-0.json").write_text(json.dumps(dict(center=1024, members=members)))
    run(tmp_path, maven.verify(0, 0), reject=True)


def test_retail_tail_is_unseen_until_scoring(tmp_path):
    row = b'{"price":3}\n'
    held = b'{"price":null}\n'
    data = row * 16 + held * 2
    index = dict(size=len(data), tables=[["items", 0, 17, len(data) - len(held), 1]])
    (tmp_path / "catalog-0.json").write_text(json.dumps(index))
    (tmp_path / "catalog-0.jsonl").write_bytes(data)
    for i, expected in enumerate((["price"], [])):
        run(tmp_path, retail.solve(0, i))
        plan = json.loads((tmp_path / "constraints.json").read_bytes())
        assert plan["schema"]["items"] == expected
        score = int(run(tmp_path, retail.score(0, i)))
        assert score == 10**9 - 100000 * len(expected) - 16 - i
        run(tmp_path, retail.verify(0, i))


def test_overlap_threshold_uses_winner_and_checks_literal_matches(tmp_path):
    for stage in (0, 1):
        p = tmp_path / f"sft-{stage}"
        p.with_suffix(".txt").write_bytes(b"A"*16 + b"B"*16)
        p.with_suffix(".json").write_text(json.dumps(dict(
            records=[[0, 16, 0], [16, 16, 12]], probes=[[0, 1, "A"*16]])))
    rows = [[j, i, 1-i, 1-i, 1, 1-i] for j in (0, 1) for i in (0, 1)]
    (tmp_path / "cutoff-0.txt").write_text("25")
    (tmp_path / "retrieval.json").write_text(json.dumps(dict(cutoff=21, results=rows)))
    assert run(tmp_path, tokens.verify(1, 0)) == "21 4"
    assert run(tmp_path, tokens.score(1, 0)) == "4"
    assert (tmp_path / "cutoff-1.txt").read_text() == "21"
    run(tmp_path, tokens.verify(1, 1), reject=True)
    (tmp_path / "sft-0.txt").write_bytes(b"B"*32)
    run(tmp_path, tokens.verify(1, 0), reject=True)


def test_duckdb_meter_keeps_full_result_and_unrelated_output():
    from evaluation.workloads.runner.engine import observable
    summary = "2 165 276497 102078876 " + "1"*64 + "\n"
    bar = "\r100% ▕" + "█"*38 + "▏ (00:00:03.19 elapsed)     \n"
    command = retail.prepare(2)
    raw = dict(stdout=bar + summary, stderr="", exit_code=0)
    assert observable(raw, command=command)["stdout"] == summary
    assert observable(raw, command=tokens.prepare(2))["stdout"] == raw["stdout"]
    assert observable(dict(raw, exit_code=1), command=command)["stdout"] == raw["stdout"]
    assert observable(dict(raw, stdout_truncated=True, stdout_bytes=300),
                      command=command)["stdout"] == raw["stdout"]
    for text in (bar + summary + "warning", bar, "error\n" + bar + summary):
        assert observable(dict(raw, stdout=text), command=command)["stdout"] == text
    assert observable(dict(raw, stdout=bar + summary.replace("1", "2")), command=command)["stdout"] != summary
