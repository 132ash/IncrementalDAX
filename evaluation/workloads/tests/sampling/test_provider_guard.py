"""Budget and retry safety under uncertain responses, using only local transports."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from evaluation.workloads.common.sampling.model_client import LIMITS, Provider, provider_config


def status(code):
    return SimpleNamespace(status_code=code, json=lambda: {
        "model": "gpt-6.2-sol", "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": "Done."}],
        "usage": {"input_tokens": 100, "output_tokens": 12, "input_tokens_details": {"cached_tokens": 80},
                  "output_tokens_details": {"reasoning_tokens": 4}},
    })


def test_unknown_server_failure_retains_reservation_and_halts():
    code = 504
    async def run():
        calls = []
        async def send(payload):
            calls.append(payload)
            return status(code)

        api = Provider(provider_config(), LIMITS, transport=send)
        decision = await api.decide([], "a", time.monotonic_ns)
        assert api.indeterminate and api.tokens > 0 and api.cost > 0
        assert decision.metadata["finish_reason"] == "indeterminate"
        assert decision.metadata["estimated_cost_usd"] is None
        assert [a["status"] for a in decision.metadata["attempts"]] == [code]
        refused = await api.decide([], "b", time.monotonic_ns)
        assert refused.metadata["finish_reason"] == "provider_halted"
        assert len(calls) == 1

    asyncio.run(run())


def test_rejected_retry_is_cancelled_if_another_call_halts_during_backoff():
    code = 503
    async def run():
        backoff = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def send(payload):
            calls.append(payload)
            return status(code if len(calls) == 1 else 504)

        async def sleep(_):
            backoff.set()
            await release.wait()

        api = Provider(provider_config(), LIMITS, transport=send, sleep=sleep)
        retrying = asyncio.create_task(api.decide([], "retry", time.monotonic_ns))
        await backoff.wait()
        reservation = api.tokens, api.cost
        uncertain = await api.decide([], "unknown", time.monotonic_ns)
        assert uncertain.metadata["finish_reason"] == "indeterminate"
        release.set()
        halted = await retrying
        assert halted.metadata["finish_reason"] == "provider_halted"
        assert len(calls) == 2 and len(halted.metadata["attempts"]) == 1
        assert api.active == 0 and api.tokens == reservation[0]
        assert api.cost == pytest.approx(reservation[1])

    asyncio.run(asyncio.wait_for(run(), 2))


def test_registered_rejection_then_success_is_charged_once():
    code = 429
    async def run():
        replies = iter((status(code), status(200)))
        async def send(payload):
            return next(replies)

        api = Provider(provider_config(), LIMITS, transport=send,
                       sleep=lambda _: asyncio.sleep(0))
        reply = await api.decide([], "retry", time.monotonic_ns)
        assert [a["status"] for a in reply.metadata["attempts"]] == [code, 200]
        assert not api.indeterminate and api.tokens == 112
        assert api.cost == pytest.approx(reply.metadata["estimated_cost_usd"])

    asyncio.run(run())


@pytest.fixture
def epcc(monkeypatch):
    """Isolate the environment and HTTP before constructing the provider."""
    from unittest.mock import Mock
    from evaluation.workloads.common.sampling import model_client as client

    env = {}
    post = Mock(return_value=status(307))
    monkeypatch.setattr(client, "os", SimpleNamespace(environ=env, getenv=env.get, PathLike=client.os.PathLike))
    monkeypatch.setattr(client, "requests", SimpleNamespace(post=post, RequestException=client.requests.RequestException))
    cfg = provider_config()
    return SimpleNamespace(api=Provider(cfg, LIMITS), cfg=cfg, env=env,
                           post=post)


def test_epcc_responses_tool_turn_and_unlimited_default(epcc):
    from evaluation.workloads.common.sampling.model_client import body, tool_result

    cfg = epcc.cfg
    assert (cfg["provider"], cfg["model"], cfg["reasoning_effort"]) == ("epcc", "gpt-6.2-sol", "low")
    inputs = [dict(role="user", content="Check the current directory.")]
    response = dict(id="resp-test", model=cfg["model"], status="completed",
                    output=[dict(type="function_call", name="bash", call_id="c1", arguments='{"command":"pwd"}')],
                    usage=dict(input_tokens=24, output_tokens=6, input_tokens_details=dict(cached_tokens=10),
                               output_tokens_details=dict(reasoning_tokens=2)))
    epcc.env["EPCC_API_KEY"] = "fixture-env"
    epcc.post.return_value = SimpleNamespace(status_code=200, json=lambda: response)
    epcc.api.enable_online()
    reply = asyncio.run(epcc.api.decide(inputs, "first", time.monotonic_ns))
    payload = epcc.post.call_args.kwargs["json"]
    assert payload["model"] == cfg["model"] and payload["input"] == inputs
    assert payload["store"] is False and payload["stream"] is False
    assert payload["reasoning"]["effort"] == "low" and payload["tools"][0]["name"] == "bash"
    assert not {"max_output_tokens", "max_tokens", "messages"} & payload.keys()
    assert reply.calls == [("c1", "pwd")] and reply.metadata["finish_reason"] == "tool_calls"
    assert epcc.api.tokens == 30 and reply.metadata["usage"]["reasoning_tokens"] == 2
    output = tool_result("c1", "/app")
    assert output == dict(type="function_call_output", call_id="c1", output="/app")
    followup = body(inputs + reply.items + [output], dict(cfg, max_completion_tokens=256))
    assert followup["input"][-2:] == [response["output"][0], output] and followup["max_output_tokens"] == 256


@pytest.mark.parametrize("value", [None, "invalid key"])
def test_epcc_requires_environment_credential(epcc, value):
    if value is not None:
        epcc.env["EPCC_API_KEY"] = value
    with pytest.raises(ValueError, match="provider credential"):
        epcc.api.enable_online()
    assert epcc.api.key is None
    epcc.post.assert_not_called()


def test_epcc_pinned_endpoint(epcc):
    epcc.env["EPCC_API_KEY"] = "fixture-env"
    epcc.api.enable_online()
    reply = asyncio.run(epcc.api.decide([], "redirect", time.monotonic_ns))
    epcc.post.assert_called_once()
    args, kwargs = epcc.post.call_args
    assert args == ("https://llm-epcc.com/v1/responses",)
    assert kwargs["allow_redirects"] is False
    assert kwargs["headers"]["Authorization"] == "Bearer fixture-env"
    assert reply.metadata["finish_reason"] == "provider_failure"
    assert "fixture-" not in repr(reply.metadata)
    with pytest.raises(ValueError):
        provider_config(dict(epcc.cfg, endpoint="https://example.invalid/v1/responses"))
