"""Exercise the public scoring and sampler without model requests or guests."""
import asyncio
from collections import Counter
import json
from pathlib import Path
import subprocess

import pytest

from evaluation.rollout.events import load_campaign
from evaluation.rollout.replay.parent import check_restore_graph

TOOLS = Path(__file__).resolve().parents[2] / "workloads/tools"


@pytest.fixture(autouse=True)
def sampler_imports(monkeypatch):
    monkeypatch.syspath_prepend(str(TOOLS / "tests"))
    monkeypatch.syspath_prepend(str(TOOLS))


@pytest.mark.parametrize("task,count", [
    ("mozilla__pdf.js-20957", 3), ("build-cython-ext", 5),
])
def test_guidance_and_checks_are_separate_from_terminal_verification(task, count, capsys):
    from live_sample_rollouts import main
    from model_client import initial_messages
    from task_inputs import gaps

    def plan(strategy, guide):
        assert main(["--task", task, "--strategy", strategy, "--campaign-id", "dry",
                     "--group-size", "4", guide, "--dry-run"]) == 0
        return json.loads(capsys.readouterr().out)

    bpo = plan("bpo", "--dag-guide")
    cold = plan("cold-grpo", "--history-guide")
    beam = plan("beam-search", "--stage-guide")
    assert bpo["branch_turn"] == len(bpo["guide"]["prefix"]) == 2
    assert cold["guide"]["mode"] == "history"
    assert beam["guide"]["mode"] == "stage"
    for run in (cold, beam):
        assert "prefix" not in run["guide"]
        assert bpo["guide"]["prefix"][0] not in initial_messages("Task", guide=run["guide"])[0]["content"]
    assert [beam["budgets"][k] for k in ("width", "fanout", "depth", "max_live_vms")] == [1, 4, 8, 4]
    assert beam["complete_leaves"] and len(beam["stage_checks"]) == count
    assert cold["missing"] == beam["missing"] == bpo["missing"]
    assert "stage scorer" in gaps(TOOLS.parent / "tasks" / task, strategy="mcts")
    for command in bpo["guide"]["prefix"] + [check["command"] for check in beam["stage_checks"]]:
        subprocess.run(["bash", "-n"], input=command, text=True, check=True)
        assert "ASB_PATCH" not in command and "/tests/test_outputs" not in command


def test_eight_waves_count_passes_retain_numeric_tie_break_and_check_every_result(tmp_path):
    from live_sample_rollouts import metadata
    from model_client import Provider, provider_config
    from sampling import Sampler, budgets
    from scripted_provider import mock_response
    from task_inputs import admit
    from test_sampling_v2 import Backend, Response

    task = TOOLS.parent / "tasks/mozilla__pdf.js-20957"
    contract = admit(task, "beam-search")
    limits = budgets("beam-search", dict(width=1, fanout=4, depth=8, max_live_vms=4))
    cfg = provider_config()
    meta = metadata("waves", "beam-search", limits, cfg, contract, "fixture")
    meta["source"] = "fixture"
    plain = metadata("cold", "cold-grpo", budgets("cold-grpo"), cfg, admit(task, "cold-grpo"), "fixture")
    assert meta["task_version"] == plain["task_version"]
    commands = [p["command"] for p in meta["stage_checks"]]

    class BackendWithScores(Backend):
        async def exec(self, sid, step):
            command = step["command"]
            if command in commands:
                # Branch 3 wins with two passes, then every tie is numeric (r9 before r10).
                score = 2 if sid == 3 else 1
                return dict(exit_code=int(commands.index(command) >= score), stdout="", stderr="")
            if command == contract["verify"]["command"]:
                assert len(self.live[sid]) == 8
                return dict(exit_code=0, stdout="", stderr="")
            return await super().exec(sid, step)

    async def respond(payload):
        await asyncio.sleep(0)
        turns = sum(m["role"] == "tool" for m in payload["messages"])
        return Response(mock_response() if turns >= 8 else mock_response("step"))

    backend = BackendWithScores()
    api = Provider(cfg, limits, transport=respond)
    result = asyncio.run(Sampler(backend, meta, contract, api, tmp_path).run({}))
    assert result["status"] == "PASS" and not backend.live and not backend.snapshots
    meta, events = load_campaign(result["campaign"])
    check_restore_graph(meta, events)
    counts = Counter(e["kind"] for e in events)
    assert counts["SCORE"] == 7 * 4 * 3 and counts["VERIFY"] == 4
    assert counts["SNAPSHOT"] == 7 and counts["FORK"] == 28
    winners = [e["branch_id"] for e in events if e["kind"] == "SNAPSHOT"]
    assert winners == [f"g0-r{n}" for n in [3, 5, 9, 13, 17, 21, 25]]
    last = next(e["payload"] for e in events if e["kind"] == "SCORE" and "passed" in e["payload"])
    last["passed"] += 1
    with pytest.raises(ValueError, match="pass count"):
        check_restore_graph(meta, events)


def test_three_independent_cold_followers_can_only_see_the_completed_first_path(tmp_path):
    from live_sample_rollouts import metadata
    from model_client import Provider, provider_config
    from sampling import Sampler, budgets
    from scripted_provider import mock_response
    from task_inputs import admit
    from test_sampling_v2 import Backend, Response
    from evaluation.rollout.history import SELECTION, history_key
    from evaluation.rollout.offline_prefix import read_paths, verify_history

    contract = admit(TOOLS.parent / "tasks/mozilla__pdf.js-20957", "cold-grpo")
    limits = budgets("cold-grpo", dict(group_size=4, max_live_vms=4))
    cfg = provider_config()
    guide = dict(mode='history', selection=SELECTION, guidance='Run pwd.', schedule='first-then-three')
    meta = metadata("cold", "cold-grpo", limits, cfg, contract, "fixture", guide=guide)
    meta["source"] = "fixture"

    class Independent(Backend):
        async def exec(self, sid, step):
            answer = await super().exec(sid, step)
            return dict(answer, shell_state_id='4'*64)

    async def respond(payload):
        await asyncio.sleep(0)
        called = any(m['role'] == 'tool' for m in payload['messages'])
        return Response(mock_response() if called else mock_response('pwd'))

    backend = Independent()
    result = asyncio.run(Sampler(backend, meta, contract, Provider(cfg, limits, transport=respond), tmp_path).run({}))
    assert result["status"] == "PASS" and result['peak_live_vms'] == 3
    _, events = load_campaign(result['campaign'])
    paths = read_paths(events, history_key)
    with pytest.raises(ValueError, match='one at a time'):
        verify_history(paths)
    matches = verify_history(paths, schedule=guide['schedule'])
    assert [m['matched_turns'] for m in matches.values()] == [0,1,1,1]
    paths['g0-r4'].arrival['payload']['reference']['source_branch_id'] = 'g0-r2'
    with pytest.raises(ValueError, match='another peer'):
        verify_history(paths, schedule=guide['schedule'])
