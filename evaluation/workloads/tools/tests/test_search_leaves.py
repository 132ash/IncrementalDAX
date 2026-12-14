"""Offline checks for optional continuation after the last search expansion."""
import asyncio
from collections import Counter

import pytest

from common import ROOT
from live_sample_rollouts import metadata
from model_client import Provider, provider_config
from sampling import Sampler, budgets
from scripted_provider import mock_response
from task_inputs import admit
from test_sampling_v2 import Backend, Response
from evaluation.rollout.events import load_campaign
from evaluation.rollout.replay import Replay


pytestmark = pytest.mark.parametrize("strategy", ["beam-search", "mcts"])


async def search(path, strategy, *, complete=True, stop_after=3, timeout=False, **overrides):
    contract = admit(ROOT / "tasks/reshard-c4-data", strategy)
    contract["manifest"]["execution"]["stage_probe"] = "stage"
    contract["verify"] = dict(command="verify", timeout=30)
    limits = budgets(strategy, dict(depth=2, width=1, fanout=2, simulations=4, max_live_vms=2, **overrides))
    cfg = provider_config()
    meta = metadata("leaves", strategy, limits, cfg, contract, "fixture-build", complete_leaves=complete)
    meta["source"] = "fixture"

    class Task(Backend):
        async def exec(self, sid, step):
            result = await super().exec(sid, step)
            if step["command"] == "verify":
                result["exit_code"] = int(self.live[sid] != ["step1", "step2", "step3"])
            if timeout and step["command"] == "step3":
                result.update(exit_code=124, timed_out=True)
            return result

    async def respond(payload):
        history = [m["content"] for m in payload["messages"] if m["role"] == "tool"]
        for i, feedback in enumerate(history, 1):
            assert f"stdout:\n{i}\n" in feedback
        if len(history) >= stop_after:
            return Response(mock_response())
        return Response(mock_response(f"step{len(history) + 1}"))

    backend = Task()
    api = Provider(cfg, limits, transport=respond)
    result = await asyncio.wait_for(Sampler(backend, meta, contract, api, path).run({}), 3)
    assert not backend.live and not backend.snapshots
    campaign = load_campaign(result["campaign"])
    assert campaign[0].get("complete_leaves", False) is complete
    if not timeout:
        replay = await asyncio.wait_for(Replay(backend, campaign, wait="zero").run({}), 3)
        assert replay["status"] == "PASS"
        assert replay["successful_rollouts"] == result["successes"]
        assert not backend.live and not backend.snapshots
    return result, campaign[1]


@pytest.mark.parametrize("complete", [False, True])
def test_depth_and_continuation_share_the_same_search_shape(tmp_path, strategy, complete):
    result, events = asyncio.run(search(tmp_path, strategy, complete=complete))
    counts = Counter(e["kind"] for e in events)
    assert counts["START"] == counts["FORK"] == counts["VERIFY"] == 2
    assert counts["SNAPSHOT"] == counts["RELEASE"] == (1 if strategy == "beam-search" else 2)
    assert counts["PRUNE"] == (1 if strategy == "beam-search" else 0)
    assert result["requests"] == (8 if complete else 4)
    assert result["samples"] == 2 and result["successes"] == (2 if complete else 0)
    assert {t["terminal_reason"] for t in result["terminals"]} == {"stop" if complete else "depth_limit"}
    for terminal in result["terminals"]:
        turns = [e["turn_id"] for e in events if e["branch_id"] == terminal["branch"] and e["kind"] == "MODEL_WAIT"]
        assert turns == ([2, 3, 4] if complete else [2])
    if strategy == "mcts":
        backprop = [e for e in events if e["kind"] == "SCORE" and
                    e["payload"]["source"] == "backpropagation"]
        scores = [e["payload"] for e in backprop]
        assert [p["score"] for p in scores] == [1, 1, int(complete), int(complete)]
        assert scores[-1]["after"][0]["visits"] == 4
        first, second = [e for e in events if e["kind"] == "RELEASE"]
        assert backprop[-1]["event_id"] in first["after"]
        assert first["event_id"] in second["after"]


@pytest.mark.parametrize("options,reason", [({"max_tools": 3}, "tool_limit"), ({"max_turns": 3}, "turn_limit"),
                                             ({"stop_after": 1}, "stop")])
def test_leaf_respects_existing_limits_and_natural_stop(tmp_path, strategy, options, reason):
    result, events = asyncio.run(search(tmp_path, strategy, **options))
    assert result["status"] == "PASS" and result["samples"] == 2
    assert {t["terminal_reason"] for t in result["terminals"]} == {reason}
    assert max(e["turn_id"] for e in events if e["kind"] == "TURN_END") == (2 if reason == "stop" else 3)


def test_timeout_in_continuation_has_no_verification_or_reward(tmp_path, strategy):
    result, events = asyncio.run(search(tmp_path, strategy, timeout=True))
    assert result["status"] == "FAIL" and result["unverified"] == result["samples"] > 0
    assert {t["terminal_reason"] for t in result["terminals"]} == {"tool_timeout"}
    assert not any(e["kind"] == "VERIFY" for e in events)
    if strategy == "mcts":
        assert sum(e["kind"] == "SCORE" and e["payload"]["source"] == "backpropagation" for e in events) == 2
