"""Exercise fixed replies without VM images, credentials or model downloads."""
import asyncio
import subprocess
import sys

import pytest

from common import ROOT
from live_sample_rollouts import metadata
from record_task_fixture import C4, C4_SCRIPTS, HF, STRATEGY, FixtureSampler, TaskReplies
from sampling import budgets
from task_inputs import validate_contract
from test_sampling_v2 import Backend
from evaluation.rollout.events import load_campaign
from evaluation.rollout.replay import Replay


@pytest.mark.parametrize("task", [HF, C4])
def test_fixture_boundaries(task, tmp_path):
    strategy = STRATEGY[task]
    manifest, _, _, prompt = validate_contract(ROOT / "tasks" / task)
    manifest["execution"]["setup_probe"] = "setup"
    contract = dict(manifest=manifest, prompt=prompt, verify=dict(command="verify", timeout=30))
    replies = TaskReplies(task)
    for command in replies.commands.values():
        subprocess.run(["bash", "-n"], input=command, text=True, check=True)
    limits = budgets(strategy, dict(group_size=2, max_live_vms=2, max_tools=4, max_turns=4))
    meta = metadata("fixture-" + task, strategy, limits, replies.cfg, contract, "fixture-build")
    meta["source"] = "fixture"
    backend = Backend()
    result = asyncio.run(FixtureSampler(backend, meta, contract, replies, tmp_path).run({}))
    assert result["source"] == "fixture" and result["status"] == "PASS"
    assert result["successes"] == result["samples"] == 2
    assert result["requests"] == 0 and not replies.replies
    campaign, events = load_campaign(result["campaign"])
    assert campaign["source"] == "fixture" and campaign["provider_config"] == {"provider": "fixture"}
    kinds = [e["kind"] for e in events]
    assert kinds.count("VERIFY") == 2
    if task == HF:
        assert kinds.count("FORK") == 2 and kinds.count("START") == kinds.count("SNAPSHOT") == 1
        assert kinds.index("TURN_END") < kinds.index("SNAPSHOT") < kinds.index("FORK")
        assert [e["payload"]["score"] for e in events if e["kind"] == "SCORE"] == [0, 1, 1, 1]
        assert result["distinct_paths"] == 2
    else:
        assert kinds.count("START") == 2 and "FORK" not in kinds and "SNAPSHOT" not in kinds
        assert kinds.count("TOOL") == 6 and result["distinct_paths"] == 1
    replay = asyncio.run(Replay(backend, (campaign, events), wait="recorded", verify=True).run({}))
    assert replay["status"] == "PASS" and replay["successful_rollouts"] == 2
    assert not backend.snapshots and not backend.live


def test_c4_sample_round_trip(tmp_path):
    subprocess.run(["bash", "-e"], input=C4_SCRIPTS.split("uv sync")[0], cwd=tmp_path,
                   text=True, check=True)
    source = tmp_path / "input"
    (source / "folder").mkdir(parents=True)
    data = source / "folder/a b"
    data.write_bytes(b"0" * (14 * 1024 ** 2) + b"1")
    out = tmp_path / "output"
    subprocess.run([sys.executable, "compress.py", source, out], cwd=tmp_path, check=True)
    assert len(list(out.glob("*/*"))) == 2
    subprocess.run([sys.executable, "decompress.py", out], cwd=tmp_path, check=True)
    assert (out / "folder/a b").read_bytes() == data.read_bytes()
