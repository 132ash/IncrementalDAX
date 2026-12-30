"""Reconstruct same-version demand and physical frame matches in the two families."""
from hashlib import sha256
import json
from pathlib import Path

from evaluation.checkpoint.probes.records import archive
from evaluation.workloads.runner.backends import STREAM_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.main_report import cleanup_verified, verify_environment
from evaluation.workloads.runner.metrics import verify_events
from evaluation.workloads.runner.policy import DELIVERY
from evaluation.workloads.runner.run import read_graph
from improvements.rollouts.sharing.refill.scripts import pages
from improvements.rollouts.sharing.refill.scripts.during import through_sample
from .measure import outputs


def copies_only(rows):
    # For a DAX hit require a completed copy (D1), never a fault or read-ahead.
    return (r for r in rows if r[0] != "D" or r[4] == 1)


def active_frames(state, ordinary, source_index, frames):
    """Require a demand before the first sweep and invalidate through the final one."""
    active = dict(ordinary)
    for dev, ino, pos, pfn in frames:
        k = source_index.get((dev, ino, pos))
        if k in state["dax"] and k not in state["modified"]:
            check(k not in active, "ambiguous demand")
            active[k] = pfn
    return active


def family(folder, result, graph, name, artifact):
    events = result["events"]
    snapshot, = (e for e in events if e["kind"] == "SNAPSHOT" and e["branch_id"] == name)
    capture = snapshot["dax"]["capture"]
    indexed = result["variant"] == "C"
    raw = (folder / (name + "-sources.json")).read_bytes()
    check(sha256(raw).hexdigest() == snapshot["refill_sha256"]
          and capture["handoff_enabled"] is indexed and capture["guest_root"]["incremental_dax"] is indexed,
          "changed layout or switches")
    evidence = json.loads(raw)
    paths = {p["id"]: p for w in graph["waves"] for p in w["paths"]}

    def load(branch, start):
        meta, data, proof = archive(folder, paths[branch], events, start)
        check(meta["run_id"] == result["run_id"] and proof["metadata_sha256"] == evidence["metadata"][branch],
              "wrong diagnostic archive")
        return meta, data

    root, _ = load("setup", 0)
    base, raw = load(name, root["cut"])
    check(base["module_sha256"] == root["module_sha256"], "changed module")
    bindings = capture["bindings"]
    sizes, sources = pages.index(evidence["files"], bindings)
    live, cache, parent = pages.parent(pages.records(base, raw, base["cut"]), sizes, sources)
    # Both frozen scripts fill each part to 15 MiB except their last one.
    part = 15 * 2**20
    full, last = divmod(artifact["bytes"], part)
    eligible_files = {k[:2] for k in live}
    check(0 < last < part and full + 1 == artifact["files"]
          and sorted(sizes[k] for k in eligible_files) == [last] + [part] * full
          and len(live) == artifact["bytes"] // 4096, "eligible extents differ from the delivered layout")
    source_index = {v: k for k, v in live.items()}
    scans, at, frames = [], [], []
    for action in ("publish", "restore"):
        branch = name + "-" + action
        meta, data = load(branch, base["cut"])
        shot, = meta["during"]
        tool, = [o for o in meta["ops"] if o["kind"] == "TOOL"]
        if action == "publish":
            trigger = tool["event_id"]
            check(tool["end"] <= shot["start"], "early manifest observation")
        else:
            check(tool["start"] <= shot["start"] <= shot["end"] <= tool["end"],
                  "restore did not overlap the observation")
        check(shot["event"] == trigger and len(shot["rounds"]) == 2
              and meta["start"] <= shot["start"] <= shot["end"] <= meta["end"]
              and meta["module_sha256"] == root["module_sha256"], "unexpected sample window")
        full = pages.child(copies_only(pages.records(meta, data, tool["end"])), live, cache, bindings)
        state = pages.child(copies_only(through_sample(meta, data, shot)), live, cache, bindings)
        check(state["demand"] <= full["demand"] and (indexed or not full["dax"]), "unexpected demand")
        ram = pages.read_frames(folder, f"{branch}-{trigger}", shot, state)
        check(all(state["at_sample"][k][1] in ("refill", "tool_refill") for k in ram.keys() & state["refill"])
              and not ram.keys() & state["dax"], "ambiguous incarnation during observation")
        frames.append(active_frames(state, ram, source_index, shot["frames"]))
        scans.append(full)
        at.append(state)

    owners = {}
    for mapping in frames:
        for key, frame in mapping.items():
            check(frame > 0 and owners.setdefault(frame, key) == key, "ambiguous shared frame")
    a, b = scans
    left, right = at
    both = a["demand"] & b["demand"]
    fields = ("demand", "hot_read", "refill", "dax")
    reloads = a["refill"] & b["refill"]
    direct = a["dax"] & b["dax"]
    return dict(module=root["module_sha256"], parent=parent,
                installed=capture["incremental_installed_pages"],
                tools={k: {f: len(s[f]) for f in fields} for k, s in zip(("publish", "restore"), scans)},
                both=len(both), both_missing_at_cut=len(both & cache.lost),
                both_refilled=len(reloads), refilled_after_cut=len(reloads & cache.resident.keys()),
                both_dax=len(direct), dax_from_missing=len(direct & cache.lost),
                at_manifest=pages.pairing(left["demand"] & right["demand"], *frames),
                inherited=pages.pairing(left["hot"] & right["hot"], *frames),
                refilled=pages.pairing(left["refill"] & right["refill"], *frames),
                refilled_after_cut_sample=pages.pairing(left["refill"] & right["refill"] & cache.resident.keys(),
                                                        *frames),
                dax=pages.pairing(left["dax"] & right["dax"], *frames),
                dax_missing_sample=pages.pairing(left["dax"] & right["dax"] & cache.lost, *frames))


def report(folder):
    graph = read_graph(DELIVERY)
    raw = (folder / "result.json").read_bytes()
    result = json.loads(raw)
    target = json.loads((folder.parents[2] / "target.json").read_bytes())
    arm = result["variant"]
    flags = dict(handoff_mode="3", discard_handoff="Y") if arm == "C" else {}
    check(result["status"] == "PASS" and cleanup_verified(result) and arm in ("S", "C")
          and arm == folder.name and result["graph_id"] == graph["digest"] and result["wait"] == "zero"
          and result["switches"] == flags and not result["reclaim"] and not result["pre_run_backing_resident_bytes"]
          and int(result["memory_limits"]["memory.max"]) == 12 * 2**30
          and not any(result[k]["max"] for k in ("cg_events", "memory_events"))
          and verify_environment(folder, graph, target, result) == STREAM_BUILD, "unexpected diagnostic setup")
    verify_events(graph, result)
    artifacts = outputs(folder, result["events"])
    return dict(arm="I" if arm == "C" else arm, build=result["build_id"], digest=graph["digest"],
                result_sha256=sha256(raw).hexdigest(),
                families={n: family(folder, result, graph, n, artifacts[n + "-publish"])
                          for n in ("alpha", "beta")})


if __name__ == "__main__":
    import sys
    print(json.dumps([report(Path(p)) for p in sys.argv[1:]], indent=2))
