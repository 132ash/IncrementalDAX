"""Exercise the real request builder, trace scheduler and offline reader with a local transport."""
import asyncio
from itertools import count
import json

import pytest
import requests

from evaluation.workloads import agent_provider as epcc, flash
from evaluation.workloads.portable import portable
from evaluation.workloads.request_queue import RequestQueue
from evaluation.workloads.rollout import Rollout
from evaluation.workloads.runner.engine import Engine as Runner, graph_id, validate
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.tests.test_agent_queue import response
from evaluation.workloads.tests.test_rollout import Engine, Playback


def reply(index, action="submit", command=None):
    return dict(model=epcc.BRANCH_RESPONSE, id=f"fixture-{index}",
                choices=[dict(finish_reason="stop", message=dict(role="assistant", reasoning_content="hidden fixture",
                              content=json.dumps(dict(action=action, command=command))))],
                usage=dict(prompt_tokens=120000, completion_tokens=10000, prompt_cache_hit_tokens=100,
                           prompt_cache_miss_tokens=119900, total_tokens=130000,
                           completion_tokens_details=dict(reasoning_tokens=9800)))


def mock_epcc(monkeypatch, choose):
    serial = count()
    def transport(session, method, url, **kw):
        assert not kw["allow_redirects"]
        if method == "GET":
            return response(data=dict(success=True, group_ratio={"default": 1}, data=[dict(
                model_name=epcc.BRANCH_MODEL, enable_groups=["default"], billing_mode="tiered_expr",
                billing_expr=epcc.BRANCH_PRICING[epcc.BRANCH_MODEL])]))
        assert method == "POST" and url.endswith("/chat/completions")
        body = kw["json"]
        assert body["model"] == "deepseek-v4-flash" and body["reasoning_effort"] == "high"
        assert body["thinking"] == {"type": "enabled"} and body["response_format"] == {"type": "json_object"}
        assert not (set(body) & {"max_tokens", "max_output_tokens", "max_completion_tokens", "tools"})
        text = body["messages"][-1]["content"]
        assert "remaining_decisions" not in text and "hidden fixture" not in text
        if text == flash.PROBE:
            return response(data=reply(next(serial), "inspect", "pwd"))
        return response(data=reply(next(serial), *choose(json.loads(text))))
    monkeypatch.setattr(requests.Session, "request", transport)


def client(tmp_path, label):
    return flash.client(tmp_path / (label + ".jsonl"), label, RequestQueue(tmp_path / "queue"), key="fixture-secret")


@pytest.mark.parametrize("policy", ["tvcache", "patr", "bpo"])
def test_unbounded_paths_are_reconstructed_and_replayed(tmp_path, monkeypatch, policy):
    def choose(data):
        history = [o for o in data["history"] if "role" in o]
        if len(history) >= 24:
            return "submit", None
        if data.get("optional_next_command"):
            return "adopt", None
        if len(history) in (6, 11, 18):
            return "attempt", "echo check"
        return "inspect", "pwd"
    mock_epcc(monkeypatch, choose)
    engine = Engine("rollout-" + policy)
    g = engine.graph
    g["origin"] = flash.ORIGIN
    sampler = client(tmp_path, policy)
    asyncio.run(Rollout(g, sampler)(engine))
    g["digest"] = graph_id(g)
    assert "stages" not in g["limits"] and "budget" not in g["endings"].values()
    assert all(end in ("submitted", "prune") for end in g["endings"].values())
    assert "hidden fixture" not in sampler.ledger.read_text() and "fixture-secret" not in sampler.ledger.read_text()
    frozen = portable(g)
    assert not any(o["kind"] == "WAIT" for w in frozen["waves"] for p in w["paths"] for o in p["ops"])
    runner = Playback(frozen)
    asyncio.run(Runner.playback(runner))
    verify_events(frozen, dict(events=runner.events))
    if policy == "tvcache":
        assert len(g["turns"]["t7"]) == 25 and g["tokens"] > 20_000_000 and g["estimated_usd"] > 4
        assert g["turns"]["t7"][0]["adopt"] and len(frozen["waves"][0]["paths"]) == 1
    elif policy == "bpo":
        assert [len(g["turns"][f"trunk{i}"]) for i in range(4)] == [8, 5, 7, 5]
        assert len(g["scores"]) == 7
    else:
        assert len(g["waves"]) == 4 and len(g["turns"]["g0p0"]) == 7
        assert list(g["endings"].values()).count("prune") == 3
    first = next(iter(g["turns"].values()))[0]
    first["inference"]["body_sha256"] = "a"*64
    g["digest"] = graph_id(g)
    with pytest.raises(ValueError, match="changed Flash prompt"):
        validate(g)


@pytest.mark.parametrize("change", ["truncated", "tool", "disabled", "effort", "model", "extra", "duplicate", "usage"])
def test_no_ambiguous_or_downgraded_decision(change):
    data = reply(1)
    choice, = data["choices"]
    message = choice["message"]
    if change == "truncated":
        choice["finish_reason"] = "length"
    elif change == "tool":
        message["tool_calls"] = [{}]
    elif change == "disabled":
        message.pop("reasoning_content")
        data["usage"]["completion_tokens_details"]["reasoning_tokens"] = 0
    elif change == "effort":
        data["reasoning_effort"] = "low"
    elif change == "model":
        data["model"] = "another"
    elif change == "extra":
        message["content"] += "\n{}"
    elif change == "duplicate":
        message["content"] = '{"action":"submit","action":"submit","command":null}'
    else:
        data["usage"]["total_tokens"] += 1
    with pytest.raises(ValueError):
        epcc._answer(data, epcc.BRANCH_MODEL, flash_prompt="{}")


def test_truncated_reply_stops_queue_without_leaking_reasoning_or_executing(tmp_path, monkeypatch):
    catalog = response(data=dict(success=True, group_ratio={"default": 1}, data=[dict(
        model_name=epcc.BRANCH_MODEL, billing_mode="tiered_expr", billing_expr=epcc.BRANCH_PRICING[epcc.BRANCH_MODEL],
        enable_groups=["default"])]))
    data = reply(1, "inspect", "echo unsafe-partial-output")
    data["choices"][0]["finish_reason"] = "length"
    replies = iter([catalog, response(data=data)])
    monkeypatch.setattr(requests.Session, "request", lambda *a, **kw: next(replies))
    engine = Engine("rollout-bpo")
    engine.graph["origin"] = flash.ORIGIN
    sampler = client(tmp_path, "bpo")
    with pytest.raises(epcc.AgentProviderError, match="incomplete answer"):
        asyncio.run(Rollout(engine.graph, sampler)(engine))
    assert sampler.queue.halted and not engine.graph["waves"] and not engine.graph["turns"]["trunk0"]
    ledger = sampler.ledger.read_text()
    assert "hidden fixture" not in ledger and "unsafe-partial-output" not in ledger
    failure = json.loads(ledger.splitlines()[-1])
    assert failure["event"] == "unknown" and failure["retry_after_ns"] == 0
    assert failure["response_shape"]["finish_reason"] == "length"
    assert failure["response_shape"]["completion_tokens"] == 10000
