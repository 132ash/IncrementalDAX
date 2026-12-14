"""Exercise fixed replies without VM images, credentials or model downloads."""
import asyncio
import subprocess
import sys

import pytest

from common import ROOT
from live_sample_rollouts import metadata
from record_task_fixture import (C4, C4_CHECK, C4_SCRIPTS, C4_SHARDS, HF, XARRAY, XARRAY_CHECKOUT,
                                 STRATEGY, FixtureSampler, TaskReplies, fixture_limits)
from task_inputs import admit, isolate_checkout, validate_contract
from test_checkout_isolation import checkout
from test_sampling_v2 import Backend
from evaluation.rollout.events import load_campaign
from evaluation.rollout.replay import Replay


@pytest.mark.parametrize("task,c4_fork", [(HF, False), (C4, False), (C4, True)])
def test_fixture_boundaries(task, c4_fork, tmp_path):
    strategy = "branch-uniform" if c4_fork else STRATEGY[task]
    manifest, _, _, prompt = validate_contract(ROOT / "tasks" / task)
    manifest["execution"]["setup_probe"] = "setup"
    contract = dict(manifest=manifest, prompt=prompt, verify=dict(command="verify", timeout=30))
    replies = TaskReplies(task, c4_fork=c4_fork)
    for command in replies.commands.values():
        subprocess.run(["bash", "-n"], input=command, text=True, check=True)
    limits = fixture_limits(strategy)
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
    elif c4_fork:
        assert kinds.count("START") == kinds.count("FORK") == 1
        assert kinds.count("TOOL") == 4 and result["distinct_paths"] == 2
        fork, = [e for e in events if e["kind"] == "FORK"]
        assert fork["payload"]["parent_turn_id"] == 2
        assert kinds.index("VERIFY") < kinds.index("FORK")
    else:
        assert kinds.count("START") == 2 and "FORK" not in kinds and "SNAPSHOT" not in kinds
        assert kinds.count("TOOL") == 6 and result["distinct_paths"] == 1
    replay = asyncio.run(Replay(backend, (campaign, events), wait="recorded", verify=True).run({}))
    assert replay["status"] == "PASS" and replay["successful_rollouts"] == 2
    assert not backend.snapshots and not backend.live


def test_xarray_checkout_rejects_extra_objects(checkout):
    repo, git, bootstrap, base, _ = checkout
    check = "cd /testbed\n" + XARRAY_CHECKOUT
    assert bootstrap(check).returncode != 0
    assert bootstrap(isolate_checkout("/testbed", base)).returncode == 0
    assert bootstrap(check).returncode == 0
    (repo / "extra").write_text("unreachable")
    git("hash-object", "-w", "extra")
    assert bootstrap(check).returncode != 0


@pytest.mark.parametrize("code,summary,expected", [
    (1, "12 failed, 3 warnings in 4.23s", "PASS"),
    (1, "11 failed, 1 passed in 4.23s", "FAIL"),
    (1, "collection error", "FAIL"),
    (2, "12 failed in 4.23s", "FAIL"),
])
def test_xarray_baseline_fork(tmp_path, code, summary, expected):
    strategy = STRATEGY[XARRAY]
    contract = admit(ROOT / "tasks" / XARRAY, strategy)
    verifier = contract["verify"]["command"]

    class Baseline(Backend):
        async def exec(self, sid, step):
            if step["command"] == verifier:
                return dict(exit_code=code, stdout=summary + "\n", stderr="")
            return await super().exec(sid, step)

    replies = TaskReplies(XARRAY)
    for command in replies.commands.values():
        subprocess.run(["bash", "-n"], input=command, text=True, check=True)
        assert "ASB_PATCH" not in command
    meta = metadata("fixture-" + XARRAY, strategy, fixture_limits(strategy), replies.cfg, contract, "fixture-build")
    meta["source"] = "fixture"
    backend = Baseline()
    result = asyncio.run(FixtureSampler(backend, meta, contract, replies, tmp_path).run({}))
    assert result["status"] == expected and not backend.live and not backend.snapshots
    assert result["requests"] == result["successes"] == 0 and result["verified_failures"] == 2
    if expected == "PASS":
        assert result["baseline_verifiers"] == [dict(exit_code=1, failed=12)] * 2
        campaign, events = load_campaign(result["campaign"])
        fork, = [e for e in events if e["kind"] == "FORK"]
        assert fork["payload"]["parent_turn_id"] == 2 and result["distinct_paths"] == 2
        assert [e["payload"]["command"] for e in events if e["kind"] == "VERIFY"] == [verifier] * 2
        replay = asyncio.run(Replay(backend, (campaign, events), wait="recorded", verify=True).run({}))
        assert replay["status"] == "PASS" and replay["verified_rollouts"] == 2 and not replay["successful_rollouts"]


def test_c4_sample_round_trip(tmp_path):
    subprocess.run(["bash", "-e"], input=C4_SCRIPTS.split("uv sync")[0], cwd=tmp_path,
                   text=True, check=True)
    source = tmp_path / "c4_sample"
    (source / "folder").mkdir(parents=True)
    data = source / "folder/a b"
    data.write_bytes(b"0" * (14 * 1024 ** 2) + b"1")
    out = tmp_path / "fixture-shards"
    subprocess.run([sys.executable, "compress.py", source, out], cwd=tmp_path, check=True)
    assert len(list(out.glob("*/*"))) == 2
    shards = C4_SHARDS.replace("/tmp/fixture-shards.json", "shards.json")
    def check(script, success=True):
        result = subprocess.run(["bash"], cwd=tmp_path, input=script, text=True, capture_output=True)
        assert (result.returncode == 0) == success, result.stderr

    check(shards.replace("MODE", "save"))
    part = sorted(out.glob("*/*"))[-1]
    contents = part.read_bytes()
    part.write_bytes(bytes([contents[0] ^ 1]) + contents[1:])
    check(shards.replace("MODE", "check"), False)
    part.write_bytes(contents)
    check(shards.replace("MODE", "check"))
    subprocess.run([sys.executable, "decompress.py", out], cwd=tmp_path, check=True)
    assert (out / "folder/a b").read_bytes() == data.read_bytes()
    verify = C4_CHECK.replace("uv run --offline --no-sync python", "python3").replace("9898", "1")
    check(verify)
    (out / "extra").mkdir()
    check(verify, False)
    (out / "extra").rmdir()
    (out / "folder/a b").unlink()
    (out / "folder/a b").symlink_to(data)
    check(verify, False)


def test_sequential_bash_import_preserves_waits_and_boundaries(tmp_path):
    from record_task_fixture import TraceReplies
    from sampling import budgets
    from evaluation.rollout.replay import timing_plan

    data = (b'{"command":"cd /tmp"}\n'
            b'{"command":"pwd", "wait_ns":1000000, "expected_exit_code":0}\n'
            b'{"command":"pwd", "cwd":"/app","execution":{"mode":"subshell"}}\n')
    replies = TraceReplies(data, "/app")
    limits = budgets("cold-grpo", dict(group_size=1, max_tools=3, max_turns=3))
    task = admit(ROOT / "tasks" / XARRAY, "cold-grpo")
    task["verify"]["command"] = "verify"
    meta = metadata("trace", "cold-grpo", limits, replies.cfg, task, "fixture-build")
    meta.update(source="fixture", input_trace_sha256=replies.digest)
    result = asyncio.run(FixtureSampler(Backend(), meta, task, replies, tmp_path).run({}))
    assert result["status"] == "PASS" and not result["input_exit_differences"]
    assert result["planned_tools"] == result["returned_tools"] == 3
    campaign = load_campaign(result["campaign"])
    assert timing_plan(campaign[1])["wait_ns"] == 1000000
    assert [e["payload"]["command"] for e in campaign[1] if e["kind"] == "TOOL"] == [
        "cd /tmp", "pwd", "(cd /app && bash -c pwd)"]
    replay = asyncio.run(Replay(Backend(), campaign).run({}))
    assert replay["status"] == "PASS" and replay["tool_check"] == "execution"
    assert replay["timing"]["wait_requested_ns"] == 1000000


@pytest.mark.parametrize("data", [b'', b'{"command":"ls","wait_ns":-1}',
                                   b'{"command":"ls","tool":"edit"}', b'{"command":"ls","execution":{"mode":"unknown"}}'])
def test_invalid_import_is_rejected_before_vm(data):
    from record_task_fixture import TraceReplies
    with pytest.raises(ValueError):
        TraceReplies(data, "/testbed")


def test_historical_backbone_uses_asb_contract(monkeypatch):
    from record_task_fixture import exp3_backbone, TraceReplies

    monkeypatch.syspath_prepend(str(ROOT.parent / "AgentSandboxBench/scripts"))
    task = admit(ROOT / "tasks" / XARRAY, "cold-grpo")
    data = exp3_backbone(ROOT / "tasks" / XARRAY / "trajectories/legacy_exp3", task)
    replies = TraceReplies(data, "/testbed")
    assert len(replies.commands) == len(replies.expected) == 35
    assert replies.expected["g0-r1-1"] == 1
    assert "command cat >/dev/null" in replies.commands["g0-r1-8"]
    verifier = task["verify"]["command"]
    assert verifier.index("hashlib.sha256") < verifier.index("git checkout-index")
    subprocess.run(["bash", "-n"], input=verifier, text=True, check=True)


def test_import_timeout_leaves_an_incomplete_trace(tmp_path):
    from record_task_fixture import TraceReplies
    from sampling import budgets

    class Timeout(Backend):
        async def exec(self, sid, step):
            return dict(stdout="", stderr="", timed_out=True, exit_code=124)

    replies = TraceReplies(b'{"command":"first"}\n{"command":"last"}', "/testbed")
    task = admit(ROOT / "tasks" / XARRAY, "cold-grpo")
    meta = metadata("trace", "cold-grpo", budgets("cold-grpo"), replies.cfg, task, "fixture-build")
    meta.update(source="fixture", input_trace_sha256=replies.digest)
    result = asyncio.run(FixtureSampler(Timeout(), meta, task, replies, tmp_path).run({}))
    assert result["status"] == "FAIL"
    assert result["unverified"] == 1 and result["returned_tools"] == 1 and result["planned_tools"] == 2
