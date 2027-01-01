"""Verify upstream samples using the same checks during collection and offline audit."""
import math
from evaluation.workloads.common.sampling import agent_provider as epcc
from evaluation.workloads.common.graphs.portable import portable
from evaluation.workloads.runner import evidence as rollout
from evaluation.workloads.runner.events import canonical, check, identity
from evaluation.workloads.runner.run import read_graph, read_trajectory
from evaluation.workloads.runner.runtime import load_asb_runtime

read = rollout.read


def close(a, b):
    return math.isclose(a, b, rel_tol=0., abs_tol=1e-12)


def charge(entry):
    args = [entry[k] for k in ("prompt_tokens", "completion_tokens", "cache_hit_tokens", "cache_write_tokens")]
    inp, out, hits, writes = args
    check(all(type(n) is int and n >= 0 for n in args) and inp and 0 < out <= epcc.MAX_OUTPUT
          and hits + writes <= inp and (not writes or entry["model"] not in (epcc.FALLBACK, epcc.BRANCH_MODEL))
          and close(entry["cost_usd"], epcc._price(entry["model"], *args)), "unverified usage or price")
    return inp + out


def clean(result):
    proof = result["service_cleanup"]
    rollout.clean(proof)
    check(proof["verified"] and not any(proof[k] for k in ("unexpected_vms", "source_fds",
          "unreleased_sandbox_handles", "unreleased_snapshot_count")), "unclean sample")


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
          and result["memory_mib"] == graph["input"]["spec"]["memory_mib"]
          and result["prepared_cache_verified"]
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
    path = frozen_dir / (label + ".json")
    frozen = read_graph(path)
    check(path.read_bytes() == canonical(frozen) + b"\n", "noncanonical export")
    if "tool_edit" in frozen:
        from evaluation.workloads.common.graphs.rollout_inventory import sampling_view
        frozen = sampling_view(frozen)
    check(portable(graph) == frozen and read(frozen_dir / (graph["task"] + ".input.json")) == graph["input"],
          "different sample or input")
    return graph, frozen, result


def physical_paths(folder, graph, result):
    # TVCache sampling includes every verification and supplement. Replay cannot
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


def verification_wave(folder, graph, result):
    """Match a fresh, inference-free TVCache check to the closed supplemental VM receipts.

    The failed-attempt audit checks all original dispatches, responses and
    charges. Keep each host clock and its VM identities in its own receipt.
    """
    from . import design, flash, shared
    original = folder.parents[1] / "failed" / (folder.name + "-1")
    failed = read(original / "result.json")
    partial = read(original / "partial.json")
    before = partial["graph"]
    events = read(original / "failed-events.json")
    decision = before["design"]["t" + str(len(before["requests"]))]
    check(graph["strategy"] == shared.TV and graph["schedule"] == flash.DESIGNED
          and graph["requests"] and failed["status"] == "FAIL" and failed["rollout_started"]
          and failed["runtime"] != result["runtime"] and failed["prepared_cache_key"] == result["prepared_cache_key"]
          and partial["unfinished_wave"] and before["waves"] == graph["waves"][:-1]
          and read(folder / "verification.json") == dict(partial=identity(partial), review=decision["review"]),
          "different TVCache verification source")
    for key in ("registration_digest", "design", "requests", "sources", "input", "donors", "provider"):
        check(before[key] == graph[key], "changed TVCache selection")
    for wave in before["waves"]:
        path, = wave["paths"]
        name = path["id"]
        check(name.startswith("s") and all(before[k].get(name) == graph[k].get(name)
              for k in ("turns", "scores", "endings")), "changed TVCache supplement")
        previous = 0
        for event in (e for e in events if e["branch_id"] == name):
            check(previous <= event["start_ns"] <= event["end_ns"], "invalid supplement timing")
            if event["kind"] == "WAIT":
                check(0 < path["ops"][event["index"]]["ns"] <= event["start_ns"] - previous,
                      "inference outside supplemental VM")
            previous = event["end_ns"]
    design.check_journal(original, graph, dict(events=events))
    final = graph["waves"][-1]
    check(all("reuse" in turn for p in final["paths"] for turn in graph["turns"][p["id"]])
          and [p["id"] for p in final["paths"]] == ["t0", "t1", "t2", "t3"]
          and sum(event["kind"] == "START" for event in result["events"]) == 4,
          "expected four new VMs and no new decisions")
    physical_paths(folder, dict(graph, waves=[final]), result)
