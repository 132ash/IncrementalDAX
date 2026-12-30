"""Second-round layout diagnosis. All page counts refer to 4 KiB source pages."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path

from evaluation.workloads.runner.audit import check_policy, readbacks
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump, metrics, verify_events
from evaluation.workloads.runner.policy import CAPS, GRAPHS
from evaluation.workloads.runner.ram_verify import validate_audit
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.vm.dax_evidence import validate_dax

from evaluation.archive.checkpoint.edges import Layout
from evaluation.archive.checkpoint.grouping import POLICIES, compare, join

LABEL = "ruff-patr-long"


def identities(root):
    for name, role in (("sources", "body"), ("nodes", "index")):
        for item in root[name][1:]:
            if item:
                yield tuple(item["identity"]), role
    for item in root["ram"]:
        yield tuple(item), "ram"


def usage(row, phase, known, required):
    """Count observed inodes only once. Missing names alone never prove disk release."""
    data = row["usage_" + phase]
    observed = {tuple(f["identity"]): f for f in data["files"]}
    check(required <= observed.keys() <= known.keys() and len(observed) == len(data["files"]),
          "unexpected, missing or duplicate backed file")
    stats = dict(phase=phase, missed=data["missed"], unknown_size=0, untracked_names=0,
                 open_deleted=0, fds=0, maps=0, body=0, index=0, ram=0, outside_roots=0)
    for key, f in observed.items():
        stats["fds"] += f["fds"]
        stats["maps"] += f["maps"]
        if f["allocated"] is None:
            stats["unknown_size"] += 1
            continue
        stats[known[key]] += f["allocated"]
        if not f["links"] and f["fds"]:
            stats["open_deleted"] += f["allocated"]
        if f["links"] != f["names"]:
            stats["untracked_names"] += 1
        if key not in required:
            stats["outside_roots"] += f["allocated"]
    return stats, observed


def tables(graph, run, trace, records):
    captures = {e["branch_id"]: e["dax"]["capture"] for e in run["events"] if e["kind"] == "SNAPSHOT"}
    check([e["branch_id"] for e in run["events"] if e["kind"] == "RELEASE"]
          == [k for wave in graph["waves"] for k in wave["release"]], "changed release order")
    held, layouts, bodies, known = {}, {}, {}, {}
    result = defaultdict(list)
    divergence = {}
    for i, (wave, row) in enumerate(zip(graph["waves"], records, strict=True)):
        saves = [p["save"] for p in wave["paths"] if p["save"]]
        check(set(saves) == row["saved"].keys() and row["graph"] == graph["digest"], "wrong wave")
        for name in saves:
            root = row["saved"][name]
            cap = captures[name]
            check(root["generation"] == cap["generation"] and cap["handoff_enabled"]
                  and cap["compaction"] is None and cap["payload_copy_bytes"] == 0
                  and [(j, s["identity"], s["bytes"], root["source_sectors"][j] * 512)
                       for j, s in enumerate(root["sources"]) if s] ==
                      [(s["slot"], s["identity"], s["bytes"], s["live_bytes"]) for s in cap["sources"]],
                  "changed capture or relocation")
            held[name] = dict(identities(root))
            layouts[name] = Layout(trace, name, root)
            known.update(held[name])
        before = {k: role for sources in held.values() for k, role in sources.items()}
        pre, observed = usage(row, "before", known, before.keys())
        result["footprint"].append(dict(wave=i, **pre))
        for name in wave["release"]:
            del layouts[name], held[name]
        check(sorted(held) == row["held"], "unexpected roots after release")
        after = {k for sources in held.values() for k in sources}
        post, remain = usage(row, "after", known, after)
        result["footprint"].append(dict(wave=i, **post))
        following = records[i + 1] if i + 1 < len(records) else None
        exited = {k for k in before.keys() - after if before[k] == "body"}
        next_seen = {tuple(f["identity"]) for f in following["usage_after"]["files"]} if following else set()
        per_root, live, shared, counts, free = join(layouts, bodies, i)
        fractions = [s["live_bytes"] / s["bytes"] for name in held
                     for s in captures[name]["sources"] if s["slot"]]
        nodes = max((sum(b["kind"] == 1 for b in captures[name]["bindings"]) for name in held), default=0)
        check(nodes < 24, "node budget exhausted")

        def allocated(keys):
            return sum(observed[k]["allocated"] for k in keys)

        result["unions"].append(dict(wave=i, saves=len(saves), held=len(held), sources=len(live),
            **counts, min_live=min(fractions, default=None), max_nodes=nodes,
            exited_bytes=allocated(exited), seen_after_bytes=allocated(exited & remain.keys()),
            seen_next_bytes=allocated(exited & next_seen) if following else None,
            next_barrier_ns=following["before_ns"] - row["after_ns"] if following else None))
        for policy in POLICIES:
            costs = compare(bodies, per_root, live, shared, policy, free)
            # The frozen memberships remain useful for diagnosis after divergence,
            # but never accumulate hypothetical savings after a different decision.
            result["groups"].append(dict(wave=i, **costs, prior_auto=policy in divergence))
            if costs["auto_roots"]:
                divergence.setdefault(policy, i)
        for k in list(bodies):
            if k not in live:
                del bodies[k]
    check(not held and not bodies, "unreleased roots")
    return result


def report(batch, dest):
    graph = read_graph(GRAPHS / (LABEL + ".json"))
    folder = batch / "replay" / LABEL / "C"
    trace = folder / "source-trace"
    raw = (folder / "result.json").read_bytes()
    run = json.loads(raw)
    verify_events(graph, run)
    check_policy(run, "C")
    validate_audit(run, json.loads((folder / "ram-verified.json").read_bytes()))
    dax = validate_dax(run["events"], run["backend"], fair=True)
    m = metrics(run)
    check(run["source_trace"] and m["arm"] == "C" and m["cap_gib"] == CAPS[LABEL]
          and m["graph"] == graph["digest"] and not m["reclaim"] and m["wait"] == "recorded"
          and not run["switches"] and list(readbacks(run)), "not the reference C replay")
    for event in run["events"]:
        for kind in ("guest_capabilities", "exit_guest_capabilities"):
            cache = event.get(kind, {}).get("native_cache")
            if cache:
                check(all(cache[k] == v for k, v in dict(count_writes="N", handoff_mode="0",
                      discard_handoff="N", discard_sample="0").items()), "unexpected treatment")
    manifest = (trace / "waves.jsonl").read_bytes()
    rows = tables(graph, run, trace, list(map(json.loads, manifest.splitlines())))
    # Fork receipts repeat a parent's capture, so charge seal time only at publication.
    seal_ns = sum(e["dax"]["capture"]["seal_ns"] for e in run["events"] if e["kind"] == "SNAPSHOT")
    rows["layout_run"] = [dict(**m, **dax, seal_ms=seal_ns / 1e6, result_sha256=sha256(raw).hexdigest(),
                               trace_sha256=sha256(manifest).hexdigest())]
    dest.mkdir(parents=True, exist_ok=False)
    for name, items in rows.items():
        dump(dest / (name + ".csv"), items)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("dest", type=Path)
    report(**vars(parser.parse_args()))
