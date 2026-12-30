"""EPCC sampling receipts and graph-level reservations without network access."""
import asyncio
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import requests

from evaluation.workloads.common.sampling.agent_provider import (
    DEFAULT_MODEL,
    FALLBACK,
    META_KEYS,
    PRICING,
    AgentProvider,
    AgentProviderError,
)
from evaluation.workloads.runner.events import identity


def receipt(model=DEFAULT_MODEL):
    result = '{"size":7}'
    if model == FALLBACK:
        return dict(id="private-test-id", model=model, choices=[dict(finish_reason="stop",
                    message=dict(content=result))], usage=dict(prompt_tokens=90, completion_tokens=12))
    return dict(id="private-test-id", model=model, status="completed",
                output=[dict(type="message", content=[dict(type="output_text", text=result)])],
                usage=dict(input_tokens=100, output_tokens=15,
                           input_tokens_details=dict(cached_tokens=20, cache_write_tokens=10)))


def response(data=None, status=200):
    return SimpleNamespace(status_code=status, json=lambda: data)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    mock = dict(success=True, group_ratio={"default": 1}, data=[
        dict(model_name=m, billing_mode="tiered_expr", billing_expr=expr,
             enable_groups=["default"]) for m, expr in PRICING.items()
    ])
    monkeypatch.setattr(requests, "get", lambda *a, **kw: response(mock))
    monkeypatch.setenv("EPCC_API_KEY", "only-for-test")
    return tmp_path / "budget.jsonl"


def test_decision_and_private_journal(ledger):
    current = threading.current_thread()
    def check_post(url, **kw):
        assert threading.current_thread() != current
        assert url.endswith("/responses")
        assert kw["headers"]["Authorization"] == "Bearer only-for-test"
        assert not kw["allow_redirects"]
        return response(receipt())
    with pytest.MonkeyPatch.context() as mp, ThreadPoolExecutor(2) as pool:
        mp.setattr(requests, "post", check_post)
        api = AgentProvider(ledger, "graph", http_pool=pool)
        assert "EPCC_API_KEY" not in os.environ
        answer, meta = asyncio.run(api.decide("task text", "turn-1"))
    assert set(meta) == META_KEYS
    assert answer == {"size": 7} and meta["response_sha256"] == identity(answer)
    assert api.tokens == 115 and api.cost == pytest.approx((70*.135 + 20*.007 + 10*.17 + 15*.675)/1e6)
    assert not any(x in ledger.read_text() for x in ("task text", "private-test-id", "only-for-test", '"size"'))
    assert not ledger.stat().st_mode & 0o077


def test_price_drift_blocks_requests(ledger, monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **kw: response(dict(success=True, group_ratio={"default": 2})))
    monkeypatch.setattr(requests, "post", lambda *a, **kw: pytest.fail("price changed"))
    with pytest.raises(AgentProviderError, match="pricing"):
        asyncio.run(AgentProvider(ledger, "g").decide("task", "x"))


@pytest.mark.parametrize("failure", ["timeout", "403", "model", "truncated"])
def test_fallback_and_unanswered_debit_persist(ledger, monkeypatch, failure):
    def post(url, **kwargs):
        if url.endswith("/chat/completions"):
            return response(receipt(FALLBACK))
        if failure == "timeout":
            raise requests.Timeout("do not log this")
        if failure == "403":
            return response(status=403)
        return response(receipt() | ({"model": "unexpected"} if failure == "model" else {"status": "incomplete"}))
    monkeypatch.setattr(requests, "post", post)
    api = AgentProvider(ledger, "graph", prior_usd=.001)
    answer, meta = asyncio.run(api.decide("task", "x"))
    assert answer["size"] == 7 and meta["model"] == FALLBACK
    assert api.tokens > 102 and api.cost > meta["cost_usd"] + .001
    assert "do not log" not in ledger.read_text()
    assert [json.loads(line)["event"] for line in ledger.read_text().splitlines()] == [
        "initial", "catalog", "reserve", "unknown", "reserve", "receipt"]
    monkeypatch.setenv("EPCC_API_KEY", "only-for-test")
    resumed = AgentProvider(ledger, "graph")
    assert resumed.cost == pytest.approx(api.cost) and resumed.tokens == api.tokens
    monkeypatch.setenv("EPCC_API_KEY", "only-for-test")
    with pytest.raises(AgentProviderError, match="wrong graph"):
        AgentProvider(ledger, "another")


def test_simultaneous_reservations(ledger, monkeypatch):
    calls = []
    def post(*args, **kw):
        calls.append(1)
        raise requests.Timeout
    monkeypatch.setattr(requests, "post", post)
    api = AgentProvider(ledger, "g", prior_usd=3.9987)
    async def run():
        return await asyncio.gather(*(api.decide("task", str(i)) for i in range(8)), return_exceptions=True)
    assert all(isinstance(v, AgentProviderError) for v in asyncio.run(run()))
    assert len(calls) == 1 and 3.999 < api.cost < 4


def test_output_limit_applies_even_with_unused_prompt_reservation(ledger, monkeypatch):
    from evaluation.workloads.common.sampling.agent_provider import MAX_OUTPUT
    data = receipt()
    data["usage"]["output_tokens"] = MAX_OUTPUT + 1
    monkeypatch.setattr(requests, "post", lambda *a, **kw: response(data))
    api = AgentProvider(ledger, "rollout", branch=True)
    with pytest.raises(AgentProviderError, match="output budget"):
        asyncio.run(api.decide("request", "p1"))
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert rows[-1]["event"] == "receipt" and rows[-1]["completion_tokens"] == MAX_OUTPUT + 1
    assert api.cost == pytest.approx(rows[-1]["cost_usd"])
