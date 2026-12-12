"""Budget and retry safety under uncertain responses, using only local transports."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from model_client import Provider, provider_config
from sampling import budgets
from scripted_provider import mock_response


def status(code):
    return SimpleNamespace(status_code=code, json=mock_response)


@pytest.mark.parametrize("code", [500, 502, 504, 599])
def test_unknown_server_failure_retains_reservation_and_halts(code):
    async def run():
        calls = []
        async def send(payload):
            calls.append(payload)
            return status(code)

        api = Provider(provider_config(), budgets("cold-grpo"), transport=send)
        decision = await api.decide([], "a", time.monotonic_ns)
        assert api.indeterminate and api.tokens > 0 and api.cost > 0
        assert decision.metadata["finish_reason"] == "indeterminate"
        assert decision.metadata["estimated_cost_usd"] is None
        assert [a["status"] for a in decision.metadata["attempts"]] == [code]
        refused = await api.decide([], "b", time.monotonic_ns)
        assert refused.metadata["finish_reason"] == "provider_halted"
        assert len(calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("code", [429, 503])
def test_rejected_retry_is_cancelled_if_another_call_halts_during_backoff(code):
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

        api = Provider(provider_config(), budgets("cold-grpo"), transport=send, sleep=sleep)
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


@pytest.mark.parametrize("code", [429, 503])
def test_registered_rejection_then_success_is_charged_once(code):
    async def run():
        replies = iter((status(code), status(200)))
        async def send(payload):
            return next(replies)

        api = Provider(provider_config(), budgets("cold-grpo"), transport=send,
                       sleep=lambda _: asyncio.sleep(0))
        reply = await api.decide([], "retry", time.monotonic_ns)
        assert [a["status"] for a in reply.metadata["attempts"]] == [code, 200]
        assert not api.indeterminate and api.tokens == 112
        assert api.cost == pytest.approx(reply.metadata["estimated_cost_usd"])

    asyncio.run(run())
