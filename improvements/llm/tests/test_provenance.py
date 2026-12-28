"""Offline tests of provider receipt pairing, unknown charges and behavioral scoring."""
from copy import deepcopy

import pytest

from evaluation.workloads import agent_provider as epcc
from evaluation.workloads.runner.events import identity
from improvements.llm.scripts.provenance import behavioral, decisions, physical_paths, rollout, timing, verify_ledger


def ledger():
    model = epcc.DEFAULT_MODEL
    label = "c4-agent-bpo"
    prior = dict(prior_usd=.001, probe_tokens=119)
    cfg = dict(price_id=identity(epcc.PRICING), max_completion_tokens=epcc.MAX_OUTPUT)
    rows = [dict(graph=label, event="initial", usd=.001, tokens=0)]
    paths = []

    def append(event, usd=0, tokens=0, **kw):
        rows.append(dict(graph=label, event=event, index=len(rows), usd=usd, tokens=tokens, **kw))

    append("catalog", price_id=cfg["price_id"], models=[model])
    rates = epcc.RATES[model]
    bound = (1000 * max(rates[0], rates[3]) + epcc.MAX_OUTPUT * rates[1])/1e6
    cost = epcc._price(model, 110, 30)
    for i in range(13):
        call = dict(api="responses", model=model, request_id=str(i), prompt_sha256=identity(i))
        append("reserve", bound, epcc.MAX_OUTPUT + 1000, timeout_s=60, **call)
        if i == 0:
            append("unknown", reservation=len(rows)-1)
            continue
        metadata = dict(call, prompt_tokens=110, completion_tokens=30, cache_hit_tokens=0,
                        cache_write_tokens=0, observed_wait_ns=45, response_sha256=identity(dict(size=10)),
                        provider_request_sha256=identity(dict(turn=i)), cost_usd=cost)
        append("receipt", cost-bound, 140-1000-epcc.MAX_OUTPUT, reservation=len(rows)-1, **metadata)
        paths.append(dict(inference=metadata))
    graph = dict(provider=cfg, estimated_usd=.001+bound+12*cost, tokens=12*140+epcc.MAX_OUTPUT+1000,
                 waves=[dict(paths=paths[::-1])])
    return label, graph, rows, prior, set()


def test_out_of_order_paths_keep_unanswered_charge_and_distinct_calls():
    sample = ledger()
    data = verify_ledger(*sample)
    assert data["provider_attempts"] == 13 and data["provider_unknown"] == 1
    assert data["provider_receipts"] == data["decisions"] == 12
    assert data["held_usd"] > 0
    assert data["estimated_usd"] == pytest.approx(data["usage_usd"] + data["prior_usd"] + data["held_usd"])
    with pytest.raises(ValueError, match="reused"):
        verify_ledger(*sample)


def test_gpt_branch_rejects_fallback_even_in_earlier_attempts():
    _, graph, rows, prior, _ = ledger()
    label = "c4-branch-bpo"
    graph["provider"] = dict(epcc.branch_config(epcc.DEFAULT_MODEL), http_concurrency=4)
    meta = [p["inference"] for p in graph["waves"][0]["paths"]]
    rows.insert(1, deepcopy(rows[1]))
    for i, row in enumerate(rows):
        row["graph"] = label
        if i:
            row["index"] = i
        if "reservation" in row:
            row["reservation"] += 1
    result = verify_ledger(label, graph, rows, prior, set(), meta=meta)
    assert result["catalogs"] == 2 and result["models"] == epcc.DEFAULT_MODEL
    rows[1]["models"].append(epcc.FALLBACK)
    with pytest.raises(ValueError, match="fallback"):
        verify_ledger(label, graph, rows, prior, set(), meta=meta)


@pytest.mark.parametrize("key,value", [
    ("cost_usd", 0), ("cache_hit_tokens", 200), ("reservation", 22), ("request_id", "fake"),
    ("observed_wait_ns", 123), ("prompt_sha256", identity("modified")), ("usd", 1.), ("index", 20),
])
def test_receipt_tampering_is_detected(key, value):
    label, graph, rows, prior, seen = ledger()
    rows[-1][key] = value
    with pytest.raises(ValueError):
        verify_ledger(label, graph, rows, prior, seen)


def test_behavioral_failures_are_distinct_from_verifier_exit():
    tool = dict(feedback=dict(stdout='1 2 {"keep":true,"drop":false}\n', stdout_truncated=False))
    ops = dict(TOOL=tool, VERIFY=deepcopy(tool), SCORE=dict(feedback=dict(stdout="1")))
    assert behavioral("xarray", 0, ops) == dict(checks_passed=1, checks_total=2)
    ops["VERIFY"]["feedback"]["stdout"] = '1 2 {"keep":false,"drop":true}\n'
    with pytest.raises(ValueError, match="reproduce"):
        behavioral("xarray", 0, ops)


def test_strip_synthetic_wait_only_on_sampling_copy(monkeypatch):
    graph = dict(waves=[dict(paths=[dict(ops=[dict(kind="WAIT"), dict(kind="TOOL")])])])
    result = dict(events=[dict(kind="TOOL", index=1)])
    def audit(folder, frozen, receipt):
        assert frozen["waves"][0]["paths"][0]["ops"] == [dict(kind="TOOL")]
        assert receipt["events"] == [dict(kind="TOOL", index=0)]
    monkeypatch.setattr(rollout, "paths", audit)
    physical_paths(None, graph, result)
    assert len(graph["waves"][0]["paths"][0]["ops"]) == 2 and result["events"][0]["index"] == 1


def test_repeat_choices_are_preserved():
    paths = [dict(id=f"s0p{i}", parent="cut0", arguments={"size": 10}, inference={k: i for k in epcc.META_KEYS},
                  ops=[dict(command="private-command", expected="feedback-hash", kind="TOOL")]) for i in range(2)]
    rows = list(decisions("c4-agent-bpo", dict(task="c4", waves=[dict(paths=paths)])))
    assert [row["same_as_sibling"] for row in rows] == [1, 1]
    assert [row["request_id"] for row in rows] == [0, 1]
    assert "private-command" not in str(rows)
    paths[1]["arguments"]["size"] = 11
    with pytest.raises(ValueError, match="diversity"):
        list(decisions("c4-agent-bpo", dict(task="c4", waves=[dict(paths=paths)])))


def test_wait_and_prefix_time_must_match_live_sampling_window():
    p = dict(id="p", inference=dict(observed_wait_ns=7), cache_key="root", observed_cost_ns=3)
    graph = dict(waves=[dict(paths=[p])])
    result = dict(events=[dict(branch_id="p", kind="START", end_ns=10),
                          dict(branch_id="p", kind="TOOL", start_ns=17, elapsed_ns=3)])
    timing(graph, result)
    p["observed_cost_ns"] = 4
    with pytest.raises(ValueError, match="prefix"):
        timing(graph, result)
    p["inference"]["observed_wait_ns"] = 8
    with pytest.raises(ValueError, match="inference"):
        timing(graph, result)
