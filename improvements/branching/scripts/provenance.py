"""Reproduce the portable graphs and audit EPCC debits and independent VM traces."""
import argparse
import csv
from itertools import combinations
from math import fsum
from pathlib import Path

from evaluation.workloads import agent_provider as epcc, branching
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.metrics import quality
from evaluation.workloads.runner.policy import AGENT_TASKS, BRANCH_CAPS, BRANCH_WIDTHS
from improvements.llm.scripts.provenance import (
    CHECKS, behavioral, charge, clean, close, read, rollout, sample, verify_ledger,
)

STRATEGIES = tuple(policy.removeprefix("branch-") for policy in BRANCH_WIDTHS)
PROBE_GRAPH = "c4-branch-bpo"
PROBE_DIGEST = "cd0fa8a50216a6451d119addbc7a5419084a6d39a074daa6ad0f37a41bfe41e3"
GPT_PROBE_DIGEST = "f11f2301bfc5ab9335e83c86c0819497f33449d44179a4d71402cac598fa267c"


def gpt_probe_reserve(rows):
    """Recreate the C4 endpoint check. Its reservation stays separate from all VM decisions."""
    model = epcc.DEFAULT_MODEL
    prompt = branching.message("c4", branching.Step(0), [], narrow=True)
    api, body = epcc._payload(model, prompt)
    inp = len(canonical(body)) + 512
    prompt_rate, output_rate, _, write_rate = epcc.RATES[model]
    reserve = (max(prompt_rate, write_rate) * inp + epcc.MAX_OUTPUT * output_rate) / 1e6
    check([r["event"] for r in rows] == ["initial", "reserve", "receipt"]
          and rows[1]["tokens"] == inp + epcc.MAX_OUTPUT and close(rows[1]["usd"], reserve)
          and all(r["model"] == model and r["api"] == api and r["prompt_sha256"] == identity(prompt)
                  and r["price_id"] == identity(epcc.PRICING[model]) for r in rows[1:])
          and rows[1]["request_id"] == rows[2]["request_id"], "wrong GPT probe")
    return reserve


def probe_cost(base, label, seen, model):
    """Charge the one-off endpoint checks to C4 BPO, including unanswered reservations."""
    ledger, prior = base / "api-probe.jsonl", base / "upstream/costs/prior.json"
    if label != PROBE_GRAPH or not (ledger.exists() or prior.exists()):
        return dict(prior_usd=0., probe_attempts=0, probe_receipts=0, probe_tokens=0,
                    probe_debit_usd=0., probe_usage_usd=0.)
    # Both batches pin their original, independently charged endpoint checks.
    gpt = model == epcc.DEFAULT_MODEL
    check(rollout.digest(ledger) == (GPT_PROBE_DIGEST if gpt else PROBE_DIGEST), "changed probe ledger")
    rows = rollout.rows(ledger)
    reserve = gpt_probe_reserve(rows) if gpt else .06
    check(read(prior) == {PROBE_GRAPH: reserve}, "changed probe debit")
    pending, usage, attempts = {}, [], 0
    for i, row in enumerate(rows):
        event = row["event"]
        check(row["graph"] == label and row.get("index", 0) == i, "probe ledger order")
        if event == "reserve":
            check(row["usd"] > 0 and row["tokens"] > 0, "missing probe debit")
            pending[i] = row
            attempts += 1
        elif event == "receipt":
            debit = pending.pop(row["reservation"])
            rid = row["provider_request_sha256"]
            check(rid not in seen and debit["model"] == row["model"]
                  and charge(row) == row["tokens"] + debit["tokens"]
                  and close(row["cost_usd"], row["usd"] + debit["usd"]), "invalid probe receipt")
            seen.add(rid)
            usage.append(row["cost_usd"])
        else:
            if event == "unknown":
                pending.pop(row["reservation"])
            check(event in ("initial", "catalog", "unknown") and not row["usd"] and not row["tokens"],
                  "unexpected probe adjustment")
    spent = fsum(row["usd"] for row in rows)
    settled = close(fsum(usage), spent) if gpt else fsum(usage) <= spent
    check(not pending and settled and spent <= reserve, "unfunded probe")
    return dict(prior_usd=reserve, probe_attempts=attempts, probe_receipts=len(usage),
                probe_tokens=sum(row["tokens"] for row in rows), probe_debit_usd=spent,
                probe_usage_usd=fsum(usage))


def physical_paths(folder, graph, result):
    # TVCache's sample runs *all* eight paths. Its compressed replay cannot
    # attest to those VM launches, commands, observations or retirements.
    waves, waits = [], {}
    for wave in graph["waves"]:
        paths = []
        for path in wave["paths"]:
            ops = [op if op["kind"] == "WAIT" else dict(op, status=op["feedback"]["exit_code"])
                   for op in path["ops"]]
            paths.append(dict(path, ops=ops))
            for index, op in enumerate(ops):
                if op["kind"] == "WAIT":
                    waits[path["id"], index] = op["ns"]
        waves.append(dict(wave, paths=paths))
    rollout.paths(folder, dict(graph, waves=waves), result)

    # The sampling WAIT marker is emitted as soon as decide() returns. Check
    # the duration against the preceding gap on this particular live VM.
    previous = {}
    for event in result["events"]:
        name = event["branch_id"]
        if event["kind"] == "WAIT":
            duration = waits.pop((name, event["index"]))
            check(0 < duration <= event["start_ns"] - previous[name], "inference outside live path")
        previous[name] = event["end_ns"]
    check(not waits, "missing live inference")


def ties(graph):
    if graph["strategy"] != "branch-patr":
        return dict(top_tied=None, bottom_tied=None, all_tied=None)
    rounds = [sorted(graph["turns"][p["id"]][-1]["score"] for p in w["paths"])
              for w in graph["waves"][:-1]]
    return dict(top_tied=sum(row[-1] == row[-2] for row in rounds),
                bottom_tied=sum(row[0] == row[1] for row in rounds),
                all_tied=sum(row[0] == row[-1] for row in rounds))


def diversity(graph):
    """Separate complete tool trajectories, solver choices and terminal artifacts."""
    task = graph["task"]
    histories, methods = {None: []}, {None: []}
    final_methods, final_args = [], []
    parameters = {None: []}
    complete, artifacts, choices, families, checks = [], set(), set(), set(), []
    for wave in graph["waves"]:
        for path in wave["paths"]:
            name = path["id"]
            seq = histories[name] = histories[path["parent"]].copy()
            params = parameters[name] = parameters[path["parent"]].copy()
            method = methods[name] = methods[path["parent"]].copy()
            stage = sum(not solve for solve, _ in seq) - 1
            turns = graph["turns"][name]
            tools = (o for o in path["ops"] if o["kind"] == "TOOL")
            scores = (o for o in path["ops"] if o["kind"] == "SCORE")
            for i, (turn, op) in enumerate(zip(turns, tools, strict=True), 1):
                seq.append(("score" in turn, identity(op["command"])))
                if "score" not in turn:
                    stage += 1
                    continue
                args = turn["arguments"]
                choices.add(identity(args))
                params.append(identity(args))
                method.append(args.get("family", identity(args)))
                score = next(scores)
                check(int(score["feedback"]["stdout"]) == turn["score"], "unobserved score")
                if task in CHECKS:
                    ops = dict(TOOL=op, SCORE=score)
                    if i == len(turns) and not path["save"]:
                        ops.update(VERIFY=path["ops"][-1])
                    checks.append(behavioral(task, stage, ops))
                else:
                    families.add(args["family"])
            if path["decision"] == "finish":
                complete.append(tuple(seq))
                final_methods.append(tuple(method))
                final_args.append(tuple(params))
                artifacts.add(path["ops"][-2]["feedback"]["stdout"])
    solves = [tuple(cmd for solve, cmd in seq if solve) for seq in complete]
    # Strip numeric knobs, layout, branch identity, scores and observations.
    # Count convergence separately from the diversity of complete searches.
    pairs = list(combinations(solves, 2))
    return dict(changed_last_method=sum(s[-1] != s[-2] for s in final_methods),
                changed_last_args=sum(s[-1] != s[-2] for s in final_args), **ties(graph),
                completed=len(complete), distinct_paths=len(set(complete)),
                distinct_method_paths=len(set(final_methods)), distinct_final_methods=len({s[-1] for s in final_methods}),
                path_pairs=len(pairs), same_final_solve_pairs=sum(a[-1] == b[-1] for a, b in pairs),
                distinct_solve_paths=len(set(solves)), distinct_final_solves=len({s[-1] for s in solves}),
                distinct_artifacts=len(artifacts), distinct_solve=len(choices), families=len(families) or None,
                checks_passed=sum(r["checks_passed"] for r in checks) if checks else None,
                checks_total=sum(r["checks_total"] for r in checks) if checks else None)


def source(base, label, seen, *, pilot=False):
    folder = base / ("upstream/pilot" if pilot else "upstream/sample") / label
    ledger = base / ("pilot-costs" if pilot else "upstream/costs") / (label + ".jsonl")
    graph, frozen, result = sample(base, label, pilot=pilot)
    if pilot:
        check(graph["strategy"] == "branch-tvcache" and "comparison" not in graph, "wrong TVCache pilot")
    elif graph["strategy"] == "branch-tvcache":
        check(graph.get("comparison") is True, "TVCache pilot used as final sample")
    physical_paths(folder, graph, result)
    meta = [t["inference"] for turns in graph["turns"].values() for t in turns if "inference" in t]
    cfg = graph["provider"]
    check(cfg == dict(epcc.branch_config(cfg["model"]), http_concurrency=4),
          "wrong response identity or price ceiling")
    prior = probe_cost(base, label, seen, cfg["model"])
    costs = verify_ledger(label, graph, rollout.rows(ledger), prior, seen, meta=meta)
    check(sum(o["kind"] == "WAIT" for w in graph["waves"] for p in w["paths"] for o in p["ops"]) == len(meta),
          "missing model requests")
    return graph, frozen, result, costs


def audit(base, label, seen):
    upstream = base / "upstream"
    folder = upstream / "sample" / label
    ledger = upstream / "costs" / (label + ".jsonl")
    graph, frozen, result, costs = source(base, label, seen)
    pilots = int((upstream / "pilot" / label).is_dir())
    if pilots:
        # The full journal already includes these receipts. Check the saved
        # prefix independently, without charging or registering a request twice.
        trial, _, _, debit = source(base, label, set(), pilot=True)
        prefix = (base / "pilot-costs" / ledger.name).read_bytes()
        check(prefix.endswith(b"\n") and ledger.read_bytes().startswith(prefix)
              and trial["input"] == graph["input"] and debit["catalogs"] < costs["catalogs"]
              and debit["estimated_usd"] < costs["estimated_usd"], "pilot outside cumulative ledger")
        diversity(trial)
    failures = list((upstream / "failed").glob(label + "-*"))
    for directory in failures:
        failed = read(directory / "result.json")
        check(failed["status"] == "FAIL" and failed["variant"] == "A"
              and failed["backend"] == result["backend"] and failed["build_id"] == result["build_id"]
              and read(directory / "request.json")["workload"] == graph["input"], "wrong failure or excluded PASS")
        clean(failed)
    attempts = 1 + pilots + len(failures)
    check(1 + pilots <= costs["catalogs"] <= attempts, "unreported sampling attempts")
    costs = {k: round(v, 12) if k.endswith("_usd") else v for k, v in costs.items()}
    raw, replay = quality(graph), quality(frozen)
    shape = {k: replay[k] for k in ("frontier", "depth", "saves", "forks", "scores", "pruned")}
    return dict(graph=label, digest=frozen["digest"], sample_digest=graph["digest"],
                sample_attempts=attempts, pilot_attempts=pilots, sample_failures=len(failures), **costs,
                elapsed_s=result["elapsed_ns"]/1e9, model_wait_sum_s=raw["wait_sum_s"],
                sample_tools=raw["calls"], fixed_tools=raw["calls"]-costs["decisions"],
                replay_tools=replay["calls"], **shape, **diversity(graph),
                result_sha256=rollout.digest(folder / "result.json"),
                ledger_sha256=rollout.digest(ledger))


def tables(base, tasks=AGENT_TASKS, strategies=STRATEGIES):
    labels = [f"{t}-branch-{s}" for t in tasks for s in strategies]
    check(labels and len(labels) == len(set(labels)), "empty or duplicate selector")
    upstream = base / "upstream"
    for inventory in ({p.stem for p in (base / "frozen").glob("*-branch-*.json")},
                      {p.name for p in (upstream / "sample").iterdir() if p.is_dir()},
                      {p.stem for p in (upstream / "costs").glob("*.jsonl")}):
        check(set(labels) <= inventory <= BRANCH_CAPS.keys(), "incomplete or unknown sample")
    pilots = {p.name for p in (upstream / "pilot").glob("*") if p.is_dir()}
    check(pilots <= {t + "-branch-tvcache" for t in AGENT_TASKS}
          and pilots == {p.stem for p in (base / "pilot-frozen").glob("*-branch-*.json")}
          == {p.stem for p in (base / "pilot-costs").glob("*.jsonl")}, "incomplete or unknown pilot")
    for path in (upstream / "failed").glob("*"):
        label, _, suffix = path.name.rpartition("-")
        check(label in BRANCH_CAPS and suffix.isdigit() and path.is_dir(), "unknown failed sample")
    seen = set()
    return [audit(base, label, seen) for label in labels]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--tasks", nargs="+", choices=AGENT_TASKS, default=AGENT_TASKS)
    parser.add_argument("--strategies", nargs="+", choices=STRATEGIES, default=STRATEGIES)
    args = parser.parse_args()
    samples = tables(args.base, args.tasks, args.strategies)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (args.output / "sampling.csv").open("x", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=samples[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(samples)
