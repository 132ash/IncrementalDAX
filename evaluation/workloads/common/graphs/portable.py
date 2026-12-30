"""Export replay operations and expected digests. Keep raw outputs in private receipts."""

import argparse
import copy
import json
import os
from pathlib import Path

from evaluation.workloads.runner.events import canonical, check, identity

from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.inputs import recorded_workload
from evaluation.workloads.common.sampling.rollout import TRACE_ORIGINS
from evaluation.workloads.common.sampling import flash


def portable(graph, *, clock_profile=None):
    validate(graph)
    traced = graph.get("origin") in TRACE_ORIGINS
    if traced:
        from evaluation.workloads.common.sampling.rollout import TRACE
        check(graph.get("record_type") == TRACE, "expected an original trajectory")
    frozen = copy.deepcopy(graph)
    if traced:
        del frozen["record_type"]
    frozen["sample_digest"] = graph["digest"]
    frozen["digests_only"] = True
    if flash.maven_graph(graph):
        from evaluation.workloads.common.replay.replay import maven_presentation
        frozen["presentation"] = maven_presentation()
    if clock_profile is not None:
        from evaluation.workloads.common.replay.replay import PROFILES
        check(graph.get("scope") == "maven-fork" and "protocol" not in graph and clock_profile in PROFILES,
              "clock profile outside engineering fork")
        frozen["clock_profile"] = clock_profile
        frozen["base_digest"] = portable(graph)["digest"]
    shared_tv = frozen["strategy"] == "rollout-tvcache" and graph.get("schedule") in flash.FOUR_WAY
    if shared_tv:
        from evaluation.workloads.common.graphs import shared_tree
        from evaluation.workloads.common.sampling.shared import canonical_ops, split_tv
        extras, finals = split_tv(graph)
        frozen["supplements"] = [dict(p, ops=canonical_ops(graph, p)) for p in extras]
        frozen["waves"] = shared_tree.fold([dict(id=p["id"], ops=canonical_ops(graph, p)) for p in finals])
        frozen["layout"] = "offline"
    for wave in frozen["waves"]:
        for path in wave["paths"]:
            if traced:
                # Upstream logs include an inference receipt marker per
                # decision. Keep the ledger separate from executable steps.
                path["ops"] = [o for o in path["ops"] if o["kind"] != "WAIT"]
            for hit in path.get("cached_turns", ()):
                hit.pop("response", None)
                hit["commands"] = [[None, cmd] for _, cmd in hit["commands"]]
            for op in path["ops"]:
                for key in ("response", "call_id"):
                    op.pop(key, None)
                if "feedback" in op:
                    if graph["strategy"] == "delivery":
                        from evaluation.workloads.tasks.c4 import c4_delivery
                        op["expected"] = identity(c4_delivery.feedback(op["feedback"], op["command"]))
                    if graph["strategy"] == "offline-smoke":
                        from evaluation.workloads.tasks.maven.maven_smoke import PROVIDER_QUERY, feedback
                        view = feedback(op["feedback"])
                        op["expected"] = identity(view)
                        if op["command"].splitlines()[-1] == PROVIDER_QUERY:
                            # Under pipefail the same head output may leave grep with SIGPIPE.
                            op["alternate"] = dict(status=141, expected=identity(dict(view, exit_code=141)))
                    if graph.get("protocol") and op["kind"] == "TOOL":
                        from evaluation.workloads.common.replay.replay import comparison
                        compared, rules = comparison(frozen, op["feedback"])
                        if rules:
                            op.update(replay_expected=identity(compared), replay_rules=rules)
                    elif ((not traced or graph.get("scope") == "maven-fork")
                            and graph["strategy"].startswith("rollout-") and op["kind"] == "TOOL"):
                        from evaluation.workloads.common.replay.replay import replay_feedback
                        replay = identity(replay_feedback(graph["task"], op["feedback"], scope=graph.get("scope"),
                                                          profile=clock_profile))
                        if replay != op["expected"]:
                            # Keep the original key. Two timed outputs never merge by normalization.
                            op["replay_expected"] = replay
                    op["status"] = op.pop("feedback")["exit_code"]
    if graph.get("schedule") == flash.DESIGNED and graph["strategy"] == "rollout-bpo":
        # Keep the metered discovery run as provenance. Only the reconstructed
        # backbone and its four offspring execute on the compared systems.
        frozen["natural"], = frozen["waves"].pop(0)["paths"]
    if frozen["strategy"] == "rollout-tvcache" and not shared_tv:
        from evaluation.workloads.common.graphs.trie import fold
        frozen["waves"] = fold([p for w in frozen["waves"] for p in w["paths"]])
        frozen["layout"] = "offline"
    if frozen["strategy"] == "branch-tvcache":
        from evaluation.workloads.common.graphs.trie import fold
        check(frozen["layout"] == "independent", "expected eight original trajectories")
        frozen["waves"] = fold(frozen["waves"][0]["paths"])
        frozen["layout"] = "offline"
    frozen["digest"] = graph_id(frozen)
    validate(frozen)
    if traced:
        from evaluation.workloads.common.sampling.rollout import action_key, logical_paths
        def actions(data):
            return [(p["id"], [action_key(o) for o in p["ops"] if o["kind"] != "WAIT"])
                    for p in logical_paths(data)]
        if shared_tv:
            check([(p["id"], p["ops"]) for p in logical_paths(frozen)]
                  == [(p["id"], canonical_ops(graph, p)) for p in logical_paths(graph)], "changed TVCache inputs")
        else:
            check(actions(frozen) == actions(graph), "changed actions or feedback after compilation")
    return frozen


def guest_projection(raw, frozen, result, profile):
    """An offline-only engineering derivative with proven source VM identity."""
    from evaluation.workloads.common.sampling.rollout import FORK_SCOPES, PROTOCOL
    from evaluation.workloads.runner.backends import UPSTREAM
    from evaluation.workloads.common.replay.replay import (
        GUEST_RULE,
        TOOL_DIAGNOSTICS,
        diagnostic,
        guest_evidence,
        guest_inventory,
        shell_limit,
    )
    check(raw.get("scope") in FORK_SCOPES and raw.get("protocol") == PROTOCOL
          and result["backend"] == UPSTREAM and result["graph_id"] == raw["digest"]
          and portable(raw) == frozen, "expected verified original engineering fork")
    graph = copy.deepcopy(frozen)
    graph.update(guest_profile=profile, base_digest=frozen["digest"])
    events = {(e["branch_id"], e["index"]): e for e in result["events"] if e["kind"] == "TOOL"}

    def steps(g):
        for w in g["waves"]:
            for p in w["paths"]:
                for i, op in enumerate(p["ops"]):
                    if op["kind"] == "TOOL":
                        yield (p["id"], i), op

    for (key, op), (_, public) in zip(steps(raw), steps(graph), strict=True):
        e = events.pop(key)
        check(e["feedback_id"] == op["expected"] == public["expected"], "changed inventory feedback")
        compared = guest_inventory(op["feedback"], *guest_evidence(result, e))
        rule = GUEST_RULE
        if compared is None and profile == TOOL_DIAGNOSTICS:
            compared, rule = diagnostic(raw, op, op["feedback"])
            if key[0] == "trunk0" and (limit := shell_limit(op)) is not None:
                check(graph.setdefault("shell_limit", limit) == limit, "inconsistent guest process limits")
        if compared is not None:
            check("replay_expected" not in public, "overlapping guest inventory rules")
            public.update(replay_expected=identity(compared), replay_rules=[rule])
    check(not events, "extra tool evidence")
    graph["digest"] = graph_id(graph)
    validate(graph)
    verify_guest_projection(graph)
    return graph


def verify_guest_projection(graph):
    """Removing only the inventory comparison must reconstruct the original digest."""
    from evaluation.workloads.common.replay.replay import diagnostic_rule
    base = copy.deepcopy(graph)
    digest = base.pop("base_digest")
    del base["guest_profile"]
    limit = base.pop("shell_limit", None)
    removed = 0
    for w in base["waves"]:
        for p in w["paths"]:
            for op in p["ops"]:
                if diagnostic_rule(graph["guest_profile"], op.get("replay_rules")):
                    del op["replay_rules"], op["replay_expected"]
                    removed += 1
    check((removed or limit is not None) and graph_id(base) == digest, "invalid guest inventory derivation")


def export(source, target):
    raw = json.loads(source.read_bytes())
    check(raw.get("origin") not in TRACE_ORIGINS and "record_type" not in raw,
          "Raw trajectories require complete batch verification")
    if raw["strategy"].startswith("rollout-"):
        from evaluation.workloads.common.graphs.rollout_inventory import check_registration, registration
        from evaluation.workloads.runner.main_report import cleanup_verified
        check(not any(os.environ.get(k) for k in ("EPCC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY")),
              "remove credentials before rollout export")
        base = target.parent
        samples = base / "upstream/sample"
        label = raw["task"] + "-" + raw["strategy"]
        check(source == samples / label / "graph.json" and target == base / "frozen",
              "expected original rollout trace and batch export directory")
        check_registration(base, flash=False)
        expected = {r["graph"] for r in registration(flash=False)}
        check({p.name for p in samples.iterdir()} == expected, "incomplete rollout sampling batch")
        for name in expected:
            result = json.loads((samples / name / "result.json").read_bytes())
            check(result["variant"] == "A" and result["status"] == "PASS" and cleanup_verified(result)
                  and (samples / name / "graph.json").is_file()
                  and (base / "upstream/costs" / (name + ".jsonl")).is_file(),
                  "incomplete or live upstream sample")
    _write(portable(raw), target)


def export_rollouts(base, verified):
    """Compile the audited batch, binding every log to its preflight digest."""
    from evaluation.workloads.isolation import require_offline
    from evaluation.workloads.common.graphs.rollout_inventory import (
        FLASH_REGISTRATION,
        check_binding,
        check_registration,
    )
    from evaluation.workloads.runner.run import read_trajectory

    require_offline()
    flash = (base / FLASH_REGISTRATION).exists()
    expected = check_registration(base, codex=not flash, flash=flash)
    labels = [entry["graph"] for entry in expected]
    samples = base / "upstream/sample"
    check(list(verified) == labels
          and {p.name for p in samples.iterdir()} == set(labels), "incomplete rollout batch")
    checked = []
    for label in labels:
        raw = read_trajectory(samples / label / "trajectory.json")
        check_binding(raw, expected)
        check(raw["origin"] == ("epcc-flash" if flash else "codex-cli")
              and raw["digest"] == verified[label] and label == raw["task"] + "-" + raw["strategy"],
              "trajectory changed after audit")
        checked.append(raw)
    # Do not begin compiling until even the last file has been authenticated.
    for raw in checked:
        _write(portable(raw), base / "frozen", reuse=True)


def _write(graph, target, *, reuse=False):
    from evaluation.workloads.common.sampling.model_client import assert_no_secrets

    check(graph["input"] == recorded_workload(graph), "unknown workload")
    assert_no_secrets(graph)
    target.mkdir(parents=True, exist_ok=True)
    name = graph["task"] + "-" + graph["strategy"]
    # An existing shared input must be identical. Never replace a frozen graph.
    spec = target / (graph["task"] + ".input.json")
    if spec.exists():
        check(json.loads(spec.read_bytes()) == graph["input"], "different frozen input")
    else:
        with spec.open("x") as stream:
            json.dump(graph["input"], stream, indent=2)
            stream.write("\n")
    path = target / (name + ".json")
    payload = canonical(graph) + b"\n"
    if reuse and path.exists():
        check(path.read_bytes() == payload, "different frozen graph")
    else:
        with path.open("xb") as stream:
            stream.write(payload)
    print(name, graph["digest"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    export(args.source, args.target)
