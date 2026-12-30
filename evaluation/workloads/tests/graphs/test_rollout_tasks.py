"""Exercise delivery commands without the registry, model or a VM."""

import json
import shlex
import sqlite3
import subprocess

import pytest

from evaluation.workloads.inputs import workload
from evaluation.workloads.runner.policy import AGENT_TASKS
from evaluation.workloads.common.contracts import task_spec
from evaluation.workloads.tasks.tokens.contract import PROBES


def execute(directory, task, key="check"):
    spec = task_spec(task)
    cmd = spec[key].replace("cd -- " + spec["cwd"], "cd -- " + shlex.quote(str(directory)))
    cmd = cmd.replace("/opt/db/", str(directory) + "/")
    p = subprocess.run(["bash", "--norc", "-euo", "pipefail", "-c", cmd],
                       text=True, capture_output=True, check=True)
    assert not p.stderr and len(p.stdout.splitlines()) == 1
    if key == "artifact":
        return p.stdout.strip()
    obj = json.loads(p.stdout)
    assert obj["checks"] and obj["passed"] is all(obj["checks"].values())
    assert obj["score"] == sum(obj["checks"].values())
    return obj


@pytest.mark.parametrize("task", AGENT_TASKS)
def test_contract_for_pinned_image(task):
    spec = task_spec(task)
    assert spec["cwd"] == workload(task)["cwd"]
    assert spec["prompt"] and "TVCache" not in spec["prompt"]
    for key in ("check", "verify", "artifact"):
        cmd = spec[key]
        subprocess.run(["bash", "-n", "-c", cmd], check=True)
        compile(shlex.split(cmd[:-1])[-1], task, "exec")


def test_maven_run_checks_arguments_and_stderr(tmp_path):
    assert execute(tmp_path, "maven")["score"] == 0
    assert execute(tmp_path, "maven", "artifact") == "ABSENT"
    script = tmp_path / "smoke.sh"
    # Stub the CLI boundary only; source build provenance needs the real session.
    script.write_text('if [[ $1 == DEBUG ]]; then echo "DEBUG start=$2"; fi\necho "INFO order=$2"\n')
    assert execute(tmp_path, "maven", "verify")["passed"]
    digest = execute(tmp_path, "maven", "artifact")
    script.write_text(script.read_text() + "echo warning >&2\n")
    assert not execute(tmp_path, "maven")["checks"]["stderr"]
    assert execute(tmp_path, "maven", "artifact") != digest


def test_c4_checks_are_isolated_and_oversize_is_a_failed_attempt(tmp_path):
    (tmp_path / "compress.py").write_text("""
from pathlib import Path
import sys, zipfile
src, dst = map(Path, sys.argv[1:])
dst.mkdir()
with zipfile.ZipFile(dst / 'pack', 'w') as z:
    for path in src.iterdir():
        z.write(path, path.name)
""")
    decoder = tmp_path / "decompress.py"
    assert not execute(tmp_path, "c4")["passed"]
    decoder.write_text("""
from pathlib import Path
import sys, zipfile
dst = Path(sys.argv[1])
with zipfile.ZipFile(dst / 'pack') as z:
    z.extractall(dst)
(dst / 'pack').unlink()
""")
    assert execute(tmp_path, "c4")["passed"]
    script = tmp_path / "compress.py"
    script.write_text(script.read_text() + "\nwith (dst / 'pack').open('ab') as f: f.truncate(15*2**20 + 1)\n")
    assert not execute(tmp_path, "c4")["checks"]["layout"]
    assert task_spec("c4")["verify"] != task_spec("c4")["check"]


def test_tokens_misses_multiplicity_and_foreign_matches(tmp_path):
    answers = [ids[:] for _, ids in PROBES]
    answers[0] = [0]
    answers[4].pop()
    answers[6] *= 2
    (tmp_path / "search.py").write_text(f"print({answers!r})")
    result = execute(tmp_path, "tokens")["checks"]
    assert {k for k, value in result.items() if not value} == {"query0", "query4", "query6"}


def test_sentiment_rejects_booleans_and_missing_late_cue(tmp_path):
    script = tmp_path / "classify.py"
    script.write_text("print('[false,1,1,0,0]')")
    assert not execute(tmp_path, "hf")["checks"]["interface"]
    script.write_text("print('[0,1,1,0,1]')")
    assert not execute(tmp_path, "hf")["checks"]["late_negative"]


def test_retail_totals_alone_cannot_pass(tmp_path):
    item = {"rows": 884088, "nulls": {"bad": 955479}}
    (tmp_path / "quality.json").write_text(json.dumps({"schema": {"table": item}}))
    v = execute(tmp_path, "retail")
    assert v["checks"]["nulls"] and v["checks"]["rows"] and not v["checks"]["exact"]


def test_sqlite_recounts_backtest_and_checks_rerun(tmp_path):
    db = tmp_path / "european_football_2_template.sqlite"
    with sqlite3.connect(db) as con:
        con.execute('CREATE TABLE "Match"(id, home_team_goal, away_team_goal, season)')
        con.executemany('INSERT INTO "Match" VALUES(?, 1, 2, "2015/2016")', ((i,) for i in range(3326)))
    report = dict(predictions=[[i, -1] for i in range(3326)], correct=3326)
    path = tmp_path / "backtest.json"
    path.write_text(json.dumps(report))
    (tmp_path / "forecast.py").write_text("print(" + repr(path.read_text()) + ")")
    assert execute(tmp_path, "sqlite")["passed"]
    report["correct"] = 0
    path.write_text(json.dumps(report))
    v = execute(tmp_path, "sqlite")
    assert not v["checks"]["backtest"] and not v["checks"]["reproduce"]
