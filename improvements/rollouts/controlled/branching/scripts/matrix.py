"""Serial, independently cold S/IDAX comparison on variable EPCC branch graphs."""
import argparse
from collections import defaultdict
import json
from math import isfinite
from pathlib import Path
from statistics import geometric_mean

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.workloads.common.sampling.agent_provider import BRANCH_MODEL, DEFAULT_MODEL
from evaluation.workloads.inputs import workload
from evaluation.workloads.runner.backends import BRANCH_VARIANTS, STREAM_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.main_report import cleanup_verified, measure
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import (
    AGENT_CAPS, AGENT_TASKS, BRANCH_CAPS, BRANCH_DIR, BRANCH_GPT_DIR, BRANCH_WIDTHS, EXPLORE_TASKS,
)
from evaluation.workloads.runner.run import _inventory, check_inputs
from improvements.rollouts.controlled.llm.scripts.matrix import QUIET
from improvements.rollouts.runtime.readiness.scripts.audit import validate_ready
from improvements.rollouts.runtime.readiness.scripts.cold import backing
from improvements.rollouts.runtime.readiness.scripts.firstread import indexed, read, rollout
from improvements.rollouts.runtime.readiness.scripts.measure import check_handoff
from improvements.rollouts.runtime.readiness.scripts.run import ROUNDS, execute

STRATEGIES = tuple(s.removeprefix("branch-") for s in BRANCH_WIDTHS)
METRICS = ("peak_gib", "sampled_peak_gib", "avg_gib", "gib_s", "page_cache_sampled_peak_gib",
           "page_cache_avg_gib", "page_cache_gib_s", "tool_mean_ms", "tool_p95_ms",
           "checkpoint_mean_ms", "restore_mean_ms", "first_mean_ms", "seconds")
COUNTS = ("start_count", "tool_count", "checkpoint_count", "restore_count", "first_count",
          "scores", "ends", "passed", "live")


def order(rnd, tasks, strategies):
    """Subsets keep their original arm order. Reverse each pair in round two."""
    check(rnd in ROUNDS, "unknown round")
    for j in range(len(STRATEGIES)):
        for i, task in enumerate(AGENT_TASKS):
            k = (i + j) % len(STRATEGIES)
            strategy = STRATEGIES[k]
            if task in tasks and strategy in strategies:
                label = f"{task}-branch-{strategy}"
                arms = "SC" if (i + k + ROUNDS.index(rnd)) % 2 == 0 else "CS"
                for position, arm in enumerate(arms, 1):
                    yield label, arm, position


def seed_caps(base, selected):
    """Account for prebuilt images even when the pilot covers only a subset.

    seed_info reads the input image of each label. A task with no selected
    replay may not have a new graph yet. Use its frozen EPCC input solely
    for that inventory check. Only selected branch labels reach replay.
    """
    caps = {name: BRANCH_CAPS[name] for name in selected}
    active = {g.split("-", 1)[0] for g in selected}
    images = {workload(task)["spec"]["image"]["reference"]: task for task in AGENT_TASKS}
    for path in (base / "seed/prepared-caches" / BRANCH_VARIANTS["S"]).glob("*.json"):
        image, = read(path)["spec"]["images"]
        task = images[image]
        if task not in active:
            other = task + "-agent-bpo"
            caps[other] = AGENT_CAPS[other]
    return caps


def validate_handoff(cuts, samples, detail, enabled, *, allow_empty):
    if detail["journal_errors"] is not None:
        check_handoff(detail, enabled, allow_empty=allow_empty)
        return
    # A cold root can have only children that save again. No probe observes
    # the root in isolation. Check the entire ancestral chain using cumulative
    # errors at descendants and leave unidentifiable discard totals blank.
    covered = {s["root"] for s in samples}
    for cut in reversed(cuts):
        if cut["root"] in covered:
            covered.add(cut["parent"])
    installed = detail["installed"]
    check(all(c["root"] in covered for c in cuts) and all(s["errors"] == 0 for s in samples)
          and detail["discard_acked"] is None and installed == detail["incremental"]
          and (installed > 0 or allow_empty if enabled else installed == 0),
          "unverified ancestor handoff")


def validate(batch, graph, arm, manifest):
    """Recheck the raw feedback, lifetime, build, prepared input and cost receipt."""
    label = graph["task"] + "-" + graph["strategy"]
    folder = batch / "replay" / label / arm
    check(list(batch.glob("replay/*/*")) == [folder], "more than one replay per environment")
    ready = validate_ready(batch, manifest, [(label, arm)], QUIET)
    seed = batch.parent / "seed"
    target = read(batch / "target.json")
    check(target == dict(read(seed / "target.json"), repeat_of=str(seed),
                         runtime_root=str(batch / "runtime")), "repeat drift")
    raw = (folder / "result.json").read_bytes()
    r = json.loads(raw)
    indexed.validate(folder, r, graph, manifest, profile=(1, 4096, BRANCH_CAPS[label]))
    start = r["rollout_start_monotonic_ns"]
    check(start > ready["samples"][-1]["ns"], "premature start")
    key, root, files = backing(folder)
    image = r["image"]["reference"].split("@")[-1]
    prepared, = (p for p in ready["prepared"] if p["arm"] == arm and p["key"] == key)
    check(prepared["image"] == image and (key, root) == (r["prepared_cache_key"], r["prepared_cache_root"])
          and Path(root).parent == seed / "prepared-caches" / r["backend"], "wrong prepared cache")
    row, events = measure(folder, graph, target, raw)
    check(not any(row[k] for k in ("cap_hits", "oom", "oom_kill"))
          and row["page_cache_available"], "missing cache counters or memory limit hit")
    counts, probes = indexed.cut_counters(r)
    cuts = list(indexed.cuts(r, counts))
    detail = indexed.timing(r, label, cuts)
    validate_handoff(cuts, probes, detail, arm == "C", allow_empty=graph["task"] not in EXPLORE_TASKS)
    check(detail["passed"] == detail["ends"] > 0, "verification did not pass")
    row.update(precheck_intervals=len(ready["samples"])-1, observed_checkpoints=len(probes),
               scores=sum(e["kind"] == "SCORE" for e in r["events"]),
               **{k: detail[k] for k in ("live", "ends", "passed", "ram_mib", "read_mib", "write_mib",
                                         "installed", "discard_acked", "handoff_ms")})
    return row, events, files, prepared, (ready["samples"][0]["ns"], start + r["elapsed_ns"])


def attempt(base, rnd, label, arm, failures, *, digest=None):
    """Retain startup failures in their original folders. Never rerun a PASS."""
    prefix = f"{rnd}-{label}-{arm}"
    batches = [base / prefix, *sorted(base.glob(prefix + "-retry*"))]
    if not batches[0].exists():
        check(len(batches) == 1, "missing original batch")
        return batches[0]
    for n, batch in enumerate(batches):
        check(batch.name == (prefix if not n else f"{prefix}-retry{n:02}"), "missing retry")
        path = batch / "replay" / label / arm / "result.json"
        key = dict(round=rnd, graph=label, arm="I" if arm == "C" else arm, attempt=n+1)
        if not (batch / "ready.json").exists():
            check((batch / "target.json").is_file() and not any(batch.glob("runtime/*"))
                  and not any(batch.glob("replay/*")), "inspect interrupted precheck before proceeding")
            failures.append(dict(key, status="NO_START"))
            continue
        r = read(path)
        if digest is not None and (r["status"] == "PASS" or r.get("graph_id") is not None):
            check(r.get("graph_id") == digest, "another graph in this batch " + label)
        if r["status"] == "PASS":
            check(batch == batches[-1], "repeated successful cell")
            return batch
        # A failed initial START can already have entered the rollout phase.
        startup = not r.get("rollout_started") or (
            not r.get("events") and "aenv start fail" in r.get("error", "")
            and not (path.parent / "feedback.jsonl").exists())
        check(r["status"] == "FAIL" and r["variant"] == arm and r["backend"] == BRANCH_VARIANTS[arm]
              and cleanup_verified(r) and startup, "inspect failed replay before proceeding")
        failures.append(dict(key, result_sha256=rollout.digest(path), status="FAIL", cleanup_verified=True))
    return base / f"{prefix}-retry{len(batches):02}"


def compare(runs, rounds, labels):
    table = {(r["round"], r["graph"], r["arm"]): r for r in runs}
    check(len(runs) == len(table) == 2*len(rounds)*len(labels)
          and len({r["result_sha256"] for r in runs}) == len(runs), "incomplete or duplicate replays")
    groups, pairs = defaultdict(list), []
    for graph in labels:
        check(len({table[r, graph, "S"]["digest"] for r in rounds}) == 1, "graph changed between rounds")
        task, strategy = graph.split("-branch-")
        cohort = "six" if task in EXPLORE_TASKS else "controls"
        for rnd in rounds:
            s, i = (table[rnd, graph, a] for a in "SI")
            first = "S" if s["position"] == 1 else "I"
            check(all(s[k] == i[k] for k in (*COUNTS, "digest", "build"))
                  and {s["position"], i["position"]} == {1, 2}
                  and i["ordinal"] - s["ordinal"] == i["position"] - s["position"], "unmatched pair")
            pair = dict(round=rnd, graph=graph, first=first)
            for key in METRICS:
                check(all(isfinite(v[key]) and v[key] > 0 for v in (s, i)), f"invalid {key}")
                pair[key + "_pct"] = 100 * (i[key] / s[key] - 1)
            pairs.append(pair)
            for group in (graph, task, strategy, cohort, cohort + "-" + strategy, "all"):
                groups[group].append(pair)
    summary = []
    for label, group in groups.items():
        row = dict(group=label, pairs=len(group),
                   tools_over_5=sum(p["tool_mean_ms_pct"] > 5 for p in group),
                   wall_over_5=sum(p["seconds_pct"] > 5 for p in group),
                   peak_lower=sum(p["peak_gib_pct"] < 0 for p in group))
        for key in METRICS:
            for arm in "SI":
                row[arm + "_" + key] = geometric_mean(table[p["round"], p["graph"], arm][key] for p in group)
            row[key + "_pct"] = (row["I_" + key] / row["S_" + key] - 1) * 100
        summary.append(row)
    return pairs, summary


def inventory(branch_gpt, labels=BRANCH_CAPS):
    """The two catalogs share every graph label. Bind both the model and the manifest."""
    if branch_gpt:
        return check_inputs(BRANCH_GPT_DIR, BRANCH_CAPS, model=DEFAULT_MODEL)
    if (BRANCH_DIR / "digests.csv").exists() or labels.keys() == BRANCH_CAPS.keys():
        return check_inputs(BRANCH_DIR, BRANCH_CAPS, model=BRANCH_MODEL)
    return _inventory(BRANCH_DIR, labels, model=BRANCH_MODEL)


def matrix(base, rounds, tasks, strategies, *, run=False, retry=False, branch_gpt=False):
    labels = {f"{t}-branch-{s}": BRANCH_CAPS[f"{t}-branch-{s}"] for t in tasks for s in strategies}
    graphs = inventory(branch_gpt, labels)
    paths = {g: BRANCH_GPT_DIR / (g + ".json") for g in labels} if branch_gpt else None
    manifest = read(base / "manifest.json")
    flags = manifest["standard_kvm"]
    check(manifest["build_id"] == build_identity(manifest) and flags["build"] == STREAM_BUILD
          and all(flags[k] is True for k in ("base", "firstread", "indexed", "stream")), "wrong stream build")
    caps = seed_caps(base, labels) if run else None
    entries, failures, images, payloads = [], [], {}, {}
    for rnd in rounds:
        for label, arm, position in order(rnd, tasks, strategies):
            batch = attempt(base, rnd, label, arm, failures, digest=graphs[label]["digest"])
            if not batch.exists():
                check(run and (retry or "-retry" not in batch.name), "missing cell or pending retry " + batch.name)
                execute(base, batch.name, [(label, arm)], caps=caps, quiet_intervals=QUIET,
                        expected_build=STREAM_BUILD, graph_paths=paths)
            row, events, files, prepared, bounds = validate(batch, graphs[label], arm, manifest)
            task = graphs[label]["task"]
            check(payloads.setdefault(task, files) == files, "different image backing across arms or rounds")
            check(images.setdefault((task, row["arm"]), prepared) == prepared, "preparation drift")
            entries.append((bounds, dict(round=rnd, position=position, **row), events))
            print(batch.name, "peak GiB", round(row["peak_gib"], 3), "tool ms", round(row["tool_mean_ms"], 2),
                  "wall s", round(row["seconds"], 3), flush=True)
    # Pilot subsets can run before the rest. Reconstruct the actual order from
    # receipt times, independently of the order used to select tasks for report.
    runs, events = [], []
    end = 0
    for idx, ((begin, stop), row, details) in enumerate(sorted(entries, key=lambda x: x[0]), 1):
        check(end < begin < stop, "overlapping replay groups")
        end = stop
        row.update(ordinal=idx)
        runs.append(row)
        events.extend(dict(round=row["round"], ordinal=idx, **event) for event in details)
    pairs, summary = compare(runs, rounds, labels)
    preparation = [dict(task=t, arm=a, image=p["image"], prepare_s=p["elapsed_ns"]/1e9,
                        logical_gib=p["size"]/2**30) for (t, a), p in images.items()]
    return dict(runs=runs, events=events, pairs=pairs, summary=summary, preparation=preparation, failures=failures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("action", choices=("run", "report"))
    parser.add_argument("--round", choices=ROUNDS, nargs="+", required=True)
    parser.add_argument("--tasks", choices=AGENT_TASKS, nargs="+", default=AGENT_TASKS)
    parser.add_argument("--strategies", choices=STRATEGIES, nargs="+", default=STRATEGIES)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--retry-startup", action="store_true")
    parser.add_argument("--branch-gpt", action="store_true", help="use the separately frozen GPT branch graphs")
    args = parser.parse_args()
    if args.action == "report" and (not args.output or args.retry_startup):
        parser.error("report requires --output and cannot retry")
    if any(len(set(v)) != len(v) for v in (args.round, args.tasks, args.strategies)):
        parser.error("repeated selector")
    data = matrix(args.base.resolve(strict=True), args.round, args.tasks, args.strategies,
                  run=args.action == "run", retry=args.retry_startup, branch_gpt=args.branch_gpt)
    if args.output:
        args.output.mkdir(mode=0o700)
        for name, rows in data.items():
            dump(args.output / (name + ".csv"), rows)
