"""Budget accounting with no network, keys or real model replies."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from common import ROOT
from evaluation.rollout.events import canonical, load_campaign
from evaluation.rollout.replay import Replay
from live_sample_rollouts import metadata
from model_client import Provider, body, completion_reservation, initial_messages, provider_config
from sampling import Sampler, budgets
from scripted_provider import mock_response
from task_inputs import admit
from test_sampling_v2 import Backend, Response


MESSAGES = initial_messages("private text 一二三")


def reply(status=200, finish="stop"):
    data = mock_response()
    data["choices"][0]["finish_reason"] = finish
    return SimpleNamespace(status_code=status, json=lambda: data)


async def decide(api, name):
    call = await api.decide(MESSAGES, name, time.monotonic_ns)
    assert "private text" not in json.dumps(call.metadata)
    assert "Mock reasoning" not in json.dumps(call.metadata)
    return call.metadata


@pytest.mark.parametrize("thinking,effort,reserve", [
    ("enabled", "low", 65536), ("enabled", "max", 131072), ("disabled", "low", 8192),
])
def test_server_default_omits_max_tokens_and_accounts_for_long_replies(thinking, effort, reserve):
    cfg = provider_config() | dict(thinking=thinking, reasoning_effort=effort)
    assert cfg["max_completion_tokens"] is None
    assert completion_reservation(cfg) == reserve

    async def send(payload):
        assert "max_tokens" not in payload
        assert payload["thinking"]["type"] == thinking
        assert api.tokens == len(canonical(payload)) + 128 + 16 * len(MESSAGES) + reserve
        return SimpleNamespace(status_code=200, json=lambda: mock_response(tokens=5000))

    api = Provider(cfg, budgets("cold-grpo"), transport=send)
    result = asyncio.run(decide(api, "long"))
    assert result["finish_reason"] == "stop" and result["completion_reserved_tokens"] == reserve
    assert api.tokens == 5100 and not api.indeterminate


def test_explicit_reply_limit_and_openai_profile():
    cfg = provider_config()
    del cfg["max_completion_tokens"]
    assert "max_tokens" not in body(MESSAGES, provider_config(cfg))
    cfg.update(max_completion_tokens=4096)
    assert body(MESSAGES, cfg)["max_tokens"] == completion_reservation(cfg) == 4096
    cfg.update(provider="openai")
    del cfg["thinking"]
    assert body(MESSAGES, provider_config(cfg))["max_output_tokens"] == 4096
    for invalid in (None, False, 0, -1):
        with pytest.raises(ValueError, match="max_completion_tokens"):
            provider_config(cfg | dict(max_completion_tokens=invalid))


def test_context_rejection_counts_serialized_bytes_without_a_request():
    cfg = provider_config()
    cfg["max_context_tokens"] = completion_reservation(cfg)
    api = Provider(cfg, budgets("cold-grpo"), transport=lambda _: pytest.fail("sent"))
    result = asyncio.run(decide(api, "context"))
    assert not result["attempts"] and result["usage"] is None
    assert result["finish_reason"] == "context_limit"
    total = len(canonical(body(MESSAGES, cfg))) + 128 + 16 * len(MESSAGES) + completion_reservation(cfg)
    assert result["admission"] == dict(limit="max_context_tokens", requested=total,
                                       remaining=cfg["max_context_tokens"])
    assert api.tokens == api.cost == 0


def test_length_is_a_billed_reply_and_settles_before_the_next_slot():
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def send(payload):
            started.set()
            await release.wait()
            return reply(finish="length")

        limits = budgets("cold-grpo", dict(max_inflight_requests=1))
        api = Provider(provider_config(), limits, transport=send)
        first_task = asyncio.create_task(decide(api, "length"))
        await started.wait()
        api.budgets["max_total_tokens"] = api.tokens + 112
        queued = asyncio.create_task(decide(api, "next"))
        await asyncio.sleep(0)
        release.set()
        first = await first_task
        assert first["finish_reason"] == "length" and "admission" not in first
        assert len(first["attempts"]) == 1 and first["usage"]["completion_tokens"] == 12
        second = await queued
        assert second["finish_reason"] == "length" and api.tokens == 224
        assert "request_budget" not in first and "request_budget" not in second
        assert api.cost == pytest.approx(first["estimated_cost_usd"] + second["estimated_cost_usd"])

    asyncio.run(asyncio.wait_for(run(), 2))


def partial_tool_reply():
    data = mock_response("do not run", "unfinished", tokens=65536)
    choice = data["choices"][0]
    choice["finish_reason"] = "length"
    choice["message"]["tool_calls"][-1]["function"]["arguments"] = '{"command":"unfin'
    return data


def test_length_discards_all_calls_but_bills_and_verifies_prior_work(tmp_path):
    responses = iter([mock_response("prepare"), partial_tool_reply(), mock_response()])

    async def send(payload):
        return Response(next(responses))

    cfg = provider_config()
    limits = budgets("cold-grpo")
    api = Provider(cfg, limits, transport=send)
    task = admit(ROOT / "tasks/pydata__xarray-6992", "cold-grpo")
    task["verify"] = dict(command="verify", timeout=180)
    meta = metadata("length", "cold-grpo", limits, cfg, task, "fixture-build")
    meta["source"] = "fixture"
    result = asyncio.run(Sampler(Backend(), meta, task, api, tmp_path).run({}))
    assert not api.indeterminate and result["requests"] == result["requests_with_usage"] == 2
    assert result["reported_tokens"] == api.tokens == 112 + 100 + 65536
    assert result["estimated_cost_usd"] == pytest.approx(api.price(100, 12, 80) + api.price(100, 65536, 80))
    assert result["terminals"][0]["terminal_reason"] == "length"
    assert result["successes"] == 1
    campaign = load_campaign(result["campaign"])
    events = campaign[1]
    assert [e["payload"]["command"] for e in events if e["kind"] == "TOOL"] == ["prepare"]
    assert [e["kind"] for e in events[-5:]] == ["MODEL_WAIT", "TURN_END", "TERMINAL", "VERIFY", "RETIRE"]
    last = events[-5]["payload"]
    assert last["finish_reason"] == "length" and last["call_ids"] == []
    assert last["usage"]["completion_tokens"] == 65536 and "request_budget" not in last
    replay = asyncio.run(Replay(Backend(), campaign, wait="zero").run({}))
    assert replay["status"] == "PASS" and replay["successful_rollouts"] == replay["returned_tools"] == 1
    assert asyncio.run(decide(api, "sibling"))["finish_reason"] == "stop"


@pytest.mark.parametrize("finish", ["stop", "tool_calls", "length"])
def test_incomplete_tool_reply_requires_length_and_valid_usage(finish):
    data = partial_tool_reply()
    data["choices"][0]["finish_reason"] = finish
    if finish == "length":
        del data["usage"]["completion_tokens"]

    async def send(payload):
        return Response(data)

    api = Provider(provider_config(), budgets("cold-grpo"), transport=send)
    decision = asyncio.run(decide(api, "malformed"))
    assert decision["finish_reason"] == "provider_protocol_error" and api.indeterminate
    assert decision["call_ids"] == [] and decision["usage"] is None


@pytest.mark.parametrize("limit", ["max_total_tokens", "max_cost_usd"])
def test_admission_counts_competing_reservation_and_restored_usage(limit):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def send(payload):
            started.set()
            await release.wait()
            return reply()

        cfg = provider_config()
        api = Provider(cfg, budgets("cold-grpo"), transport=send)
        api.tokens, api.cost = 200, 0.001  # settled at a previous clean group boundary
        prompt = len(canonical(body(MESSAGES, cfg))) + 128 + 16 * len(MESSAGES)
        tokens = prompt + completion_reservation(cfg)
        cost = api.price(prompt, completion_reservation(cfg))
        if limit == "max_total_tokens":
            requested, remaining = tokens, 500
            api.budgets[limit] = api.tokens + requested + remaining
        else:
            requested, remaining = cost, cost / 2
            api.budgets[limit] = api.cost + requested + remaining
        sibling = asyncio.create_task(decide(api, "sibling"))
        await started.wait()
        blocked = await decide(api, "blocked")
        assert blocked["finish_reason"] == "budget_exhausted" and not blocked["attempts"]
        assert api.active == 1 and api.tokens == 200 + tokens
        assert api.cost == pytest.approx(0.001 + cost)
        assert blocked["admission"]["limit"] == limit
        assert blocked["admission"]["requested"] == requested
        assert blocked["admission"]["remaining"] == pytest.approx(remaining)
        release.set()
        await sibling
        assert api.tokens == 312 and api.active == 0
        next_call = await decide(api, "next")
        assert next_call["finish_reason"] == "stop" and api.tokens == 424

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("status", [429, 503, 504])
def test_only_unconfirmed_calls_keep_a_pending_hold(status):
    async def run():
        async def send(payload):
            return reply(status)

        cfg = provider_config() | dict(max_retries=0)
        api = Provider(cfg, budgets("cold-grpo"), transport=send)
        attempted = await decide(api, "first")
        following = await decide(api, "second")
        assert api.active == 0 and "request_budget" not in following
        if status == 504:
            assert following["finish_reason"] == "provider_halted" and not following["attempts"]
            assert attempted["request_budget"] == dict(requested_tokens=api.tokens, requested_cost_usd=api.cost)
        else:
            assert following["finish_reason"] == "provider_failure"
            assert "request_budget" not in attempted and api.tokens == api.cost == 0

    asyncio.run(run())


@pytest.mark.parametrize("in_backoff", [False, True])
def test_cancelled_request_keeps_only_unconfirmed_charges(in_backoff):
    async def run():
        waiting = asyncio.Event()

        async def pause(_):
            waiting.set()
            await asyncio.Event().wait()

        async def send(payload):
            if not in_backoff:
                await pause(None)
            return reply(429)

        api = Provider(provider_config(), budgets("cold-grpo"), transport=send, sleep=pause)
        task = asyncio.create_task(decide(api, "cancelled"))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as exc:
            await task
        assert not api.active
        if in_backoff:
            assert not api.indeterminate and api.tokens == api.cost == 0
        else:
            assert api.indeterminate and api.tokens > 0 and api.cost > 0
            assert exc.value.request_budget == dict(requested_tokens=api.tokens, requested_cost_usd=api.cost)

    asyncio.run(asyncio.wait_for(run(), 2))
