"""Local-only TVCache validation and mixed-source Flash receipts."""
import asyncio
from copy import deepcopy
import json

import pytest
import requests

from evaluation.workloads.common.sampling import billing, flash
from evaluation.workloads.common.sampling.request_queue import RequestQueue
from evaluation.workloads.runner.events import identity
from evaluation.workloads.tests.epcc_fixtures import native_reply, response, scripted_http


def setup_client(tmp_path, strategy):
    label = "c4-rollout-" + strategy
    provider = flash.client(tmp_path / "ledger.jsonl", label, RequestQueue(tmp_path / "queue"),
                            native=True, key="fixture-key")
    row = dict(task="c4", strategy="rollout-" + strategy, schedule=flash.SHARED_SCHEDULE,
               native=True, protocol=flash.PROTOCOL, response_format="tool_calls")
    graph = dict(row, provider=provider.cfg, origin=flash.ORIGIN, tokens=0, estimated_usd=0.)
    return provider, row, graph


def ledger(provider, row):
    entries = [json.loads(line) for line in provider.ledger.read_bytes().splitlines()]
    groups = billing.flash_ledger(provider.graph, entries, set(), [], row, [])
    return entries, groups


def test_local_catalog_is_free_only_for_verified_four_path_reuse(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("zero-supplement TVCache must make no HTTP or price request")

    monkeypatch.setattr(requests.Session, "request", unexpected)
    client, row, graph = setup_client(tmp_path, "tvcache")
    billing.record_unmetered_tv(client)
    entries, groups = ledger(client, row)
    assert [e["event"] for e in entries] == ["initial", "catalog"]
    assert row["max_inflight"] == row["provider_receipts"] == row["estimated_usd"] == 0
    assert not groups[-1]["stopped"]
    sources = [f"rollout-bpo/b{i // 2}p{i % 2}" for i in range(4)]
    graph.update(requests=[], sources=sources, turns={
        f"t{i}": [dict(role=role, reuse=dict(source=s, index=k, expected=identity(role)))
                  for k, role in enumerate(("attempt", "submit"))] for i, s in enumerate(sources)})
    result = billing.flash_costs(graph, entries, groups)
    assert result["decisions"] == 8
    assert result["provider_attempts"] == result["estimated_usd"] == result["verified_tokens"] == 0

    for change in (dict(schedule=None), dict(strategy="rollout-patr"), dict(requests=[{}]),
                   dict(sources=sources[:3]), dict(tokens=1), dict(estimated_usd=.1)):
        with pytest.raises(ValueError, match="reuse-only|decision origin"):
            billing.flash_costs(graph | change, entries, groups)
    for change in (dict(schedule=None), dict(strategy="rollout-bpo"), dict(native=False)):
        with pytest.raises(ValueError):
            billing.flash_ledger(client.graph, entries, set(), [], row | change, [])
    local_attempts = [*entries, dict(entries[1], index=2)]
    checked = billing.flash_ledger(client.graph, local_attempts, set(), [], row, [])
    assert len(checked) == 2 and all(not g["stopped"] for g in checked)
    local_attempts[2]["event"] = "reserve"
    with pytest.raises(ValueError, match="reuse-only"):
        billing.flash_ledger(client.graph, local_attempts, set(), [], row, [])
    # A regular catalog with no dispatch remains an interrupted attempt.
    entries[1].pop("metering")
    group, = billing.flash_ledger(client.graph, entries, set(), [], row, [])
    assert group["stopped"] and group["estimated_usd"] is None


@pytest.mark.parametrize("strategy", ["patr", "tvcache"])
def test_only_inference_turns_charge_and_every_turn_counts(tmp_path, monkeypatch, strategy):
    client, row, graph = setup_client(tmp_path, strategy)
    scripted_http(monkeypatch, [response(data=native_reply(1))])
    _, meta = asyncio.run(client.decide("{}", "s0-2"))
    entries, groups = ledger(client, row)
    reused = dict(role="attempt", reuse=dict(source="rollout-bpo/trunk0", index=0, expected=identity("op")))
    graph.update(turns={"s0": [reused, dict(role="submit", inference=meta)]},
                 tokens=client.tokens, estimated_usd=client.cost)
    summary = billing.flash_costs(graph, entries, groups)
    assert summary["decisions"] == 2 and summary["provider_receipts"] == 1
    assert summary["verified_tokens"] == client.tokens and summary["estimated_usd"] == round(client.cost, 12)
    for changes in (dict(schedule=None), dict(strategy="rollout-bpo")):
        with pytest.raises(ValueError, match="decision origin"):
            billing.flash_costs(graph | changes, entries, groups)
    copied = deepcopy(graph)
    copied["turns"]["s0"][0]["inference"] = meta
    with pytest.raises(ValueError, match="decision origin"):
        billing.flash_costs(copied, entries, groups)
    with pytest.raises(ValueError, match="fresh Flash TVCache"):
        billing.record_unmetered_tv(client)
