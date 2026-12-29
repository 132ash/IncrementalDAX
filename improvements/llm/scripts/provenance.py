"""Reconstruct EPCC sampling decisions, cumulative billing and upstream VM evidence."""
import argparse
from collections import Counter
import csv
from importlib import import_module
import json
import math
from pathlib import Path
import re

from evaluation.workloads import agent_provider as epcc
from evaluation.workloads.model_client import LIMITS
from evaluation.workloads.portable import portable
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.metrics import quality
from evaluation.workloads.runner.policy import AGENT_CAPS
from evaluation.workloads.runner.run import read_graph, read_trajectory
from evaluation.workloads.runner.runtime import load_asb_runtime

rollout = import_module("improvements.agent-rollout.scripts.audit")
read = rollout.read
CHECKS = {"django": (2, 4, 6, 8), "xarray": (2, 4, 5, 6)}


def close(a, b):
    return math.isclose(a, b, rel_tol=0., abs_tol=1e-12)


def charge(entry):
    args = [entry[k] for k in ("prompt_tokens", "completion_tokens", "cache_hit_tokens", "cache_write_tokens")]
    inp, out, hits, writes = args
    check(all(type(n) is int and n >= 0 for n in args) and inp and 0 < out <= epcc.MAX_OUTPUT
          and hits + writes <= inp and (not writes or entry["model"] not in (epcc.FALLBACK, epcc.BRANCH_MODEL))
          and close(entry["cost_usd"], epcc._price(entry["model"], *args)), "unverified usage or price")
    return inp + out


def probe_cost(base, label):
    if not (base / "probe-billing.json").exists() and not (base / "upstream/costs/prior.json").exists():
        return dict(probe_attempts=0, probe_receipts=0, probe_tokens=0, probe_usage_usd=0., prior_usd=0.)
    probe = read(base / "probe-billing.json")
    prior = read(base / "upstream/costs/prior.json")
    check(prior == {probe["graph"]: probe["reserve_usd"]} and probe["graph"] in AGENT_CAPS
          and probe["group_ratio"] == 1, "unexpected probe allocation")
    if probe["graph"] != label:
        return dict(probe_attempts=0, probe_receipts=0, probe_tokens=0, probe_usage_usd=0., prior_usd=0.)
    rows = probe["attempts"]
    usage = [r for r in rows if r["status"] == 200]
    for row in rows:
        check(probe["price_expr"][row["model"]] == epcc.PRICING[row["model"]], "probe pricing")
        check(row.get("accepted") if row in usage else row.get("usage_unknown"), "unclassified probe")
    tokens = sum(charge(dict(r, cache_write_tokens=0)) for r in usage)
    check(close(sum(r["cost_usd"] for r in usage), probe["usage_usd"])
          and 0 <= probe["usage_usd"] <= prior[label], "unfunded probe")
    return dict(probe_attempts=len(rows), probe_receipts=len(usage), probe_tokens=tokens,
                probe_usage_usd=probe["usage_usd"], prior_usd=prior[label])


def verify_ledger(label, graph, entries, prior, seen, *, meta=None):
    """Replay debits in file order. Unknown or interrupted requests retain their full debit."""
    cfg = graph["provider"]
    prices = {identity(epcc.PRICING): epcc.PRICING}
    gpt_only = meta is not None and cfg["model"] == epcc.DEFAULT_MODEL
    if meta is not None and not gpt_only:
        # A branching graph may have failed GPT/GLM attempts before its
        # final attempt used the extended catalog. Retain all prior debits.
        prices[identity(epcc.BRANCH_PRICING)] = epcc.BRANCH_PRICING
    price_id = None
    check(cfg["price_id"] in prices and cfg["max_completion_tokens"] == epcc.MAX_OUTPUT
          and entries[0] == dict(event="initial", graph=label, usd=prior["prior_usd"], tokens=0),
          "unknown pricing or ledger origin")
    allowed, pending, receipts, last = (), {}, [], []
    attempts = 0
    cost, tokens, catalogs = entries[0]["usd"], 0, 0
    for i, row in enumerate(entries[1:], 1):
        event = row["event"]
        check(row["graph"] == label and row["index"] == i and type(row["tokens"]) is int, "ledger order")
        if event == "catalog":
            allowed = row["models"]
            price_id = row["price_id"]
            check(allowed and price_id in prices and set(allowed) <= prices[price_id].keys()
                  and not row["usd"] and not row["tokens"], "wrong price catalog")
            if gpt_only:
                check(allowed == [epcc.DEFAULT_MODEL], "unexpected GPT fallback")
            catalogs += 1
            last = []
            pending.clear()
        elif event == "reserve":
            model = row["model"]
            inp = row["tokens"] - epcc.MAX_OUTPUT
            api, _ = epcc._payload(model, "")
            rates = epcc.RATES[model]
            bound = (max(rates[0], rates[3])*inp + rates[1]*epcc.MAX_OUTPUT)/1e6
            check(model in allowed and row["api"] == api and 512 < inp < 128000
                  and close(row["usd"], bound) and row["timeout_s"] > 0, "invalid debit")
            pending[i] = row
            attempts += 1
            check(len(pending) <= LIMITS["max_inflight_requests"], "too many outstanding requests")
        elif event in ("receipt", "unknown"):
            debit = pending.pop(row["reservation"], None)
            check(debit is not None, "unmatched or duplicate settlement")
            if event == "unknown":
                check(not row["usd"] and not row["tokens"], "unanswered request was refunded")
            else:
                rid = row["provider_request_sha256"]
                check(re.fullmatch("[a-f0-9]{64}", rid) and rid not in seen, "reused provider response")
                seen.add(rid)
                check(all(debit[k] == row[k] for k in ("model", "request_id", "api", "prompt_sha256"))
                      and row["tokens"] <= 0 and row["usd"] <= 0
                      and row["tokens"] + debit["tokens"] == charge(row)
                      and close(row["usd"] + debit["usd"], row["cost_usd"]), "receipt does not settle debit")
                receipts.append(row)
                last.append({k: row[k] for k in epcc.META_KEYS})
        else:
            raise ValueError("unexpected ledger event")
        cost += row["usd"]
        tokens += row["tokens"]
        check(0 <= cost <= LIMITS["max_cost_usd"] and 0 <= tokens <= LIMITS["max_total_tokens"],
              "budget breach during sampling")
    if meta is None:
        meta = [p["inference"] for w in graph["waves"] for p in w["paths"]]
        check(len(meta) == 12, "incomplete agent sampling")
    check(price_id == cfg["price_id"] and len(last) == len(meta) > 0
          and Counter(map(identity, last)) == Counter(map(identity, meta))
          and tokens == graph["tokens"] and close(cost, graph["estimated_usd"]), "graph and ledger differ")
    usage = sum(r["cost_usd"] for r in receipts)
    check(tokens + prior["probe_tokens"] <= LIMITS["max_total_tokens"], "probe token budget")
    return dict(models=" ".join(sorted({m["model"] for m in meta})),
                decisions=len(meta), catalogs=catalogs, provider_attempts=attempts,
                provider_receipts=len(receipts), provider_unknown=attempts-len(receipts),
                prompt_tokens=sum(r["prompt_tokens"] for r in receipts),
                completion_tokens=sum(r["completion_tokens"] for r in receipts),
                budget_tokens=tokens, usage_usd=usage, held_usd=round(cost-usage-prior["prior_usd"], 12),
                estimated_usd=round(cost, 12), **prior)


def clean(result):
    proof = result["service_cleanup"]
    rollout.clean(proof)
    check(proof["verified"] and not any(proof[k] for k in ("unexpected_vms", "source_fds",
          "unreleased_sandbox_handles", "unreleased_snapshot_count")), "unclean sample")


def physical_paths(folder, frozen, result):
    # Sampling records a WAIT operation in the graph immediately after inference.
    # The VM event log already includes that elapsed time, without a separate WAIT event.
    graph = dict(frozen, waves=[])
    for wave in frozen["waves"]:
        paths = []
        for p in wave["paths"]:
            wait, *ops = p["ops"]
            check(wait["kind"] == "WAIT" and all(x["kind"] != "WAIT" for x in ops), "sampler wait")
            paths.append(dict(p, ops=ops))
        graph["waves"].append(dict(wave, paths=paths))
    events = [dict(e, index=e["index"] - 1) if "index" in e else e for e in result["events"]]
    rollout.paths(folder, graph, dict(result, events=events))


def timing(graph, result):
    # PathRun starts the new or restored VM before the first inference. A wait is
    # real elapsed time here, not a scheduled delay inserted by the replay engine.
    ready = {e["branch_id"]: e["end_ns"] for e in result["events"] if e["kind"] in ("START", "FORK")}
    tools = {e["branch_id"]: e for e in result["events"] if e["kind"] == "TOOL"}
    prefix_ns = 0
    for wave in graph["waves"]:
        for path in wave["paths"]:
            branch = path["id"]
            tool = tools[branch]
            check(0 < path["inference"]["observed_wait_ns"] <= tool["start_ns"] - ready[branch],
                  "inference outside branch execution")
            if "cache_key" in path:
                prefix_ns += tool["elapsed_ns"]
                check(prefix_ns == path["observed_cost_ns"], "wrong prefix cost")


def behavioral(task, stage, ops):
    """Count the code probes themselves, including failures within a successful VERIFY."""
    tool = ops["TOOL"]["feedback"]
    text = tool["stdout"]
    n, total, detail = text.strip().split(" ", 2)
    cases = json.loads(detail)
    check(not tool["stdout_truncated"] and type(cases) is dict
          and all(type(v) is bool for v in cases.values()) and int(n) == sum(cases.values())
          and int(total) == len(cases) == CHECKS[task][stage], "incorrect behavioral check totals")
    if "VERIFY" in ops:
        check(text == ops["VERIFY"]["feedback"]["stdout"], "verification did not reproduce tests")
    if "SCORE" in ops:
        check(int(ops["SCORE"]["feedback"]["stdout"]) == int(n), "score differs from tests")
    return dict(checks_passed=int(n), checks_total=int(total))


def decisions(label, graph):
    paths = {p["id"]: p for w in graph["waves"] for p in w["paths"]}
    for num, w in enumerate(graph["waves"], 1):
        for p in w["paths"]:
            name = p["id"]
            solve = not name.startswith("cut")
            stage = int(name[1]) if solve else int(name[-1])
            ops = {o["kind"]: o for o in p["ops"]}
            rank = p.get("rank")
            if rank is not None:
                check(int(ops["SCORE"]["feedback"]["stdout"]) == rank, "score not observed")
            tests = dict(checks_passed=None, checks_total=None)
            if solve and graph["task"] in CHECKS:
                tests = behavioral(graph["task"], stage, ops)
            same = None
            if solve:
                sibling = paths[f"s{stage}p{1-int(name[-1])}"]
                same = int(p["arguments"] == sibling["arguments"])
                other, = (o for o in sibling["ops"] if o["kind"] == "TOOL")
                check(bool(same) == (ops["TOOL"]["command"] == other["command"]),
                      "candidate command and parameter diversity disagree")
            yield dict(graph=label, wave=num, stage=stage, branch=name, parent=p["parent"],
                       tool="solve" if solve else "publish", arguments=canonical(p["arguments"]).decode(),
                       same_as_sibling=same, score=rank, selected=int(name == w["selected"]) if rank is not None else None,
                       decision=p.get("decision"), verified=int("VERIFY" in ops), **tests,
                       command_sha256=identity(ops["TOOL"]["command"]),
                       observation_sha256=ops["TOOL"]["expected"],
                       **{k: p["inference"][k] for k in sorted(epcc.META_KEYS)})


def upstream_sample(base, label, *, pilot=False):
    """Validate a raw trajectory and its upstream VM receipts without exporting it."""
    folder = base / ("upstream/pilot" if pilot else "upstream/sample") / label
    codex = (base / "codex-registration.json").is_file()
    flash = (base / "flash-registration.json").is_file()
    if codex or flash:
        check(not pilot and not (folder / "graph.json").exists(), "unexpected graph in raw rollout batch")
        graph = read_trajectory(folder / "trajectory.json")
    else:
        graph = read_graph(folder / "graph.json")
    check(label == graph["task"] + "-" + graph["strategy"]
          and graph["origin"] == ("codex-cli" if codex else "epcc-flash" if flash else "epcc-tools")
          and not graph.get("digests_only"), "different sample or input")
    result = read(folder / "result.json")
    check(result["status"] == "PASS" and result["graph_id"] == graph["digest"]
          and result["variant"] == "A" and result["build_id"] == rollout.BUILDS["A"]
          and result["backend"] == "agentenv-upstream" and result["wait"] == "recorded"
          and result["input_digest"] == graph["input"]["input_digest"]
          and read(folder / "request.json")["workload"] == graph["input"]
          and result["image"] == graph["input"]["spec"]["image"]
          and result["fair"] and not result["effective"]["allow_internet_access"]
          and result["memory_mib"] == graph["input"]["spec"]["memory_mib"] == 8192
          and graph["input"]["spec"]["vcpu"] == 2 and result["prepared_cache_verified"]
          and result["image_cache_reused"] and result["guest_cache_policy"] == "natural", "unverified upstream")
    clean(result)
    load_asb_runtime()
    from zero_residency import audit_zero_residency
    audit_zero_residency(folder, result)
    return graph, result


def sample(base, label, *, pilot=False):
    """Validate the upstream environment and reproduce its portable export."""
    graph, result = upstream_sample(base, label, pilot=pilot)
    frozen_dir = base / ("pilot-frozen" if pilot else "frozen")
    frozen = read_graph(frozen_dir / (label + ".json"))
    check(portable(graph) == frozen and read(frozen_dir / (graph["task"] + ".input.json")) == graph["input"],
          "different sample or input")
    return graph, frozen, result


def audit(base, label, seen):
    upstream = base / "upstream"
    folder = upstream / "sample" / label
    graph, frozen, result = sample(base, label)
    physical_paths(folder, frozen, result)
    timing(graph, result)
    rows = list(decisions(label, graph))
    entries = rollout.rows(upstream / "costs" / (label + ".jsonl"))
    costs = verify_ledger(label, graph, entries, probe_cost(base, label), seen)
    failures = list((upstream / "failed").glob(label + "-*"))
    for directory in failures:
        failed = read(directory / "result.json")
        check(failed["status"] != "PASS", "successful graph excluded")
        clean(failed)
    check(1 <= costs["catalogs"] <= len(failures)+1, "unreported sampling attempts")
    q = quality(frozen)
    tests = [d for d in rows if d["checks_total"] is not None]
    equal = sum(d["same_as_sibling"] for d in rows if d["tool"] == "solve") // 2
    distinct = {kind: len({d["arguments"] for d in rows if d["tool"] == kind}) for kind in ("publish", "solve")}
    summary = dict(graph=label, digest=frozen["digest"], sample_digest=graph["digest"],
                   sample_attempts=1+len(failures), sample_failures=len(failures), **costs,
                   elapsed_s=result["elapsed_ns"]/1e9, model_wait_sum_s=q["wait_sum_s"],
                   sibling_different=4-equal, sibling_same=equal, distinct_publish=distinct["publish"],
                   distinct_solve=distinct["solve"], saves=q["saves"], forks=q["forks"],
                   cache_hits=q["cache_hits"], scores=q["scores"], pruned=q["pruned"],
                   selected=" ".join(d["branch"] for d in rows if d["selected"]),
                   verifications=sum(d["verified"] for d in rows),
                   checks_passed=sum(d["checks_passed"] for d in tests) if tests else None,
                   checks_total=sum(d["checks_total"] for d in tests) if tests else None,
                   result_sha256=rollout.digest(folder / "result.json"),
                   ledger_sha256=rollout.digest(upstream / "costs" / (label + ".jsonl")))
    return summary, rows


def tables(base):
    labels = set(AGENT_CAPS)
    check({f.stem for f in (base / "frozen").glob("*-agent-*.json")} == labels
          and {d.name for d in (base / "upstream/sample").iterdir() if d.is_dir()} == labels
          and {f.stem for f in (base / "upstream/costs").glob("*.jsonl")} == labels, "incomplete graph matrix")
    seen, samples, rows = set(), [], []
    for label in AGENT_CAPS:
        sample, choices = audit(base, label, seen)
        samples.append(sample)
        rows.extend(choices)
    return {"sampling": samples, "decisions": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = tables(args.base)
    args.output.mkdir(mode=0o700, exist_ok=False)
    for name, records in data.items():
        with (args.output / (name + ".csv")).open("x", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=records[0], lineterminator="\n")
            writer.writeheader()
            writer.writerows(records)
