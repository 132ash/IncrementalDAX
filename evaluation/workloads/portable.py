"""Export replay operations and expected digests. Keep raw outputs in private receipts."""

import argparse
import copy
import json
import os
from pathlib import Path

from evaluation.workloads.runner.events import canonical, check, identity

from evaluation.workloads.runner.engine import graph_id, validate
from evaluation.workloads.inputs import workload
from evaluation.workloads.rollout import TRACE_ORIGINS


def portable(graph):
    validate(graph)
    traced = graph.get("origin") in TRACE_ORIGINS
    if traced:
        from .rollout import TRACE
        check(graph.get("record_type") == TRACE, "expected an original trajectory")
    frozen = copy.deepcopy(graph)
    if traced:
        del frozen["record_type"]
    frozen["sample_digest"] = graph["digest"]
    frozen["digests_only"] = True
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
                        from .tasks import c4_delivery
                        op["expected"] = identity(c4_delivery.feedback(op["feedback"], op["command"]))
                    if graph["strategy"] == "offline-smoke":
                        from .tasks.maven_smoke import PROVIDER_QUERY, feedback
                        view = feedback(op["feedback"])
                        op["expected"] = identity(view)
                        if op["command"].splitlines()[-1] == PROVIDER_QUERY:
                            # Under pipefail the same head output may leave grep with SIGPIPE.
                            op["alternate"] = dict(status=141, expected=identity(dict(view, exit_code=141)))
                    if not traced and graph["strategy"].startswith("rollout-") and op["kind"] == "TOOL":
                        from .tasks.rollout.replay import replay_feedback
                        replay = identity(replay_feedback(graph["task"], op["feedback"]))
                        if replay != op["expected"]:
                            # Keep the original key. Two timed outputs never merge by normalization.
                            op["replay_expected"] = replay
                    op["status"] = op.pop("feedback")["exit_code"]
    if frozen["strategy"] == "rollout-tvcache":
        from .trie import fold
        frozen["waves"] = fold([p for w in frozen["waves"] for p in w["paths"]])
        frozen["layout"] = "offline"
    if frozen["strategy"] == "branch-tvcache":
        from .trie import fold
        check(frozen["layout"] == "independent", "expected eight original trajectories")
        frozen["waves"] = fold(frozen["waves"][0]["paths"])
        frozen["layout"] = "offline"
    frozen["digest"] = graph_id(frozen)
    validate(frozen)
    if traced:
        from .rollout import action_key, logical_paths
        def actions(data):
            return [(p["id"], [action_key(o) for o in p["ops"] if o["kind"] != "WAIT"])
                    for p in logical_paths(data)]
        check(actions(frozen) == actions(graph), "changed actions or feedback after compilation")
    return frozen


def export(source, target):
    raw = json.loads(source.read_bytes())
    check(raw.get("origin") not in TRACE_ORIGINS and "record_type" not in raw,
          "Raw trajectories require complete batch verification")
    if raw["strategy"].startswith("rollout-"):
        from .rollout_inventory import check_registration, registration
        from .runner.main_report import cleanup_verified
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
    from .codex_provider import require_offline
    from .rollout_inventory import FLASH_REGISTRATION, check_registration, registration
    from .runner.run import read_trajectory

    require_offline()
    flash = (base / FLASH_REGISTRATION).exists()
    check_registration(base, codex=not flash, flash=flash)
    labels = [entry["graph"] for entry in registration(codex=not flash, flash=flash)]
    samples = base / "upstream/sample"
    check(len(labels) == 24 and list(verified) == labels
          and {p.name for p in samples.iterdir()} == set(labels), "incomplete rollout batch")
    checked = []
    for label in labels:
        raw = read_trajectory(samples / label / "trajectory.json")
        check(raw["origin"] == ("epcc-flash" if flash else "codex-cli")
              and raw["digest"] == verified[label] and label == raw["task"] + "-" + raw["strategy"],
              "trajectory changed after audit")
        checked.append(raw)
    # Do not begin compiling until even the last file has been authenticated.
    for raw in checked:
        _write(portable(raw), base / "frozen", reuse=True)


def _write(graph, target, *, reuse=False):
    from evaluation.workloads.model_client import assert_no_secrets

    check(graph["input"] == workload(graph["task"]), "unknown workload")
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
