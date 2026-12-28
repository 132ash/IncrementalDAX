"""Exercise model selection without a credential, network or VM."""
import asyncio
import json
import os
import subprocess
from types import SimpleNamespace

import pytest
import requests

from evaluation.workloads import agent, agent_provider as epcc, branching, isolation
from evaluation.workloads.runner.events import identity
from evaluation.workloads.runner.policy import BRANCH_DIR
from evaluation.workloads.runner.run import read_graph


def test_only_branch_sampling_accepts_explicit_gpt(tmp_path):
    fake = tmp_path / "sudo"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    fake.chmod(0o700)
    run = BRANCH_DIR.parents[2] / "run.sh"

    def route(policy, *option):
        return subprocess.run([run, "sample", tmp_path, "c4", policy, "8", *option], cwd=tmp_path,
                              env={"PATH": f"{tmp_path}:{os.defpath}", "EPCC_API_KEY": "fixture"},
                              text=True, capture_output=True)

    flag = ["--model", epcc.DEFAULT_MODEL]
    default = route("branch-bpo")
    explicit = route("branch-bpo", *flag)
    assert explicit.returncode == default.returncode == 0
    assert "--model" not in default.stdout
    assert explicit.stdout.splitlines() == default.stdout.splitlines() + flag
    assert route("agent-bpo", *flag).returncode == 2
    assert route("branch-bpo", "--model", epcc.FALLBACK).returncode == 2


@pytest.mark.parametrize("status", [200, 401, 500])
def test_gpt_receipts_never_use_glm(tmp_path, monkeypatch, status):
    monkeypatch.setenv("EPCC_API_KEY", "fixture")
    monkeypatch.setattr(isolation, "isolate_service", lambda workers: None)
    graph = dict(task="c4", strategy="branch-bpo")
    api = agent.sampler(graph, tmp_path, model=epcc.DEFAULT_MODEL).provider
    assert api.cfg == dict(provider="epcc", model="gpt-6.1-sol", response_model="gpt-6.1-sol",
                           fallback=None, price_id=identity(epcc.PRICING), http_concurrency=4,
                           max_completion_tokens=epcc.MAX_OUTPUT)
    calls = []

    def request(self, method, url, **kwargs):
        if method == "GET":
            return SimpleNamespace(status_code=200, json=lambda: dict(success=True, group_ratio={"default": 1},
                data=[dict(model_name=k, billing_mode="tiered_expr", billing_expr=v, enable_groups=["default"])
                      for k, v in epcc.PRICING.items()]))
        calls.append(kwargs["json"]["model"])
        assert url.endswith("/responses")
        reply = status if len(calls) == 1 else 200
        return SimpleNamespace(status_code=reply, json=lambda: dict(
            model=epcc.DEFAULT_MODEL, id="test-response", status="completed",
            output=[dict(type="message", content=[dict(type="output_text", text='{"choice":"A"}')])],
            usage=dict(input_tokens=75, output_tokens=4)))

    monkeypatch.setattr(requests.Session, "request", request)
    decision = api.decide("select a layout", "t0-2")
    if status != 401:
        answer, meta = asyncio.run(decision)
        assert answer == {"choice": "A"}
        assert meta["model"] == epcc.DEFAULT_MODEL and meta["api"] == "responses"
    else:
        with pytest.raises(epcc.AgentProviderError, match="no verified"):
            asyncio.run(decision)
    assert calls == [epcc.DEFAULT_MODEL] * (2 if status == 500 else 1)
    ledger = [json.loads(line) for line in api.ledger.read_text().splitlines()]
    assert ledger[1]["models"] == [epcc.DEFAULT_MODEL]
    if status == 500:
        assert [e["event"] for e in ledger[2:]] == ["reserve", "unknown", "reserve", "receipt"]
        assert ledger[3]["status"] == 500 and ledger[3]["usd"] == 0
        assert api.cost == pytest.approx(ledger[2]["usd"] + meta["cost_usd"])
    assert ledger[-1]["event"] == ("receipt" if status != 401 else "unknown")


def test_provider_change_cannot_relabel_existing_decisions():
    graph = read_graph(BRANCH_DIR / "c4-branch-bpo.json")
    graph["provider"] = dict(epcc.branch_config(epcc.DEFAULT_MODEL), http_concurrency=4)
    with pytest.raises(ValueError, match="bad sampling receipt"):
        branching.audit(graph)
