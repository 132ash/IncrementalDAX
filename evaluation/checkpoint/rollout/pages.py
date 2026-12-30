"""Recompute physical copy savings on exactly paired rollout observations."""
import argparse
import asyncio
import csv
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.checkpoint.probes.records import archive
from evaluation.checkpoint.probes.stream import GIB, PAGE
from evaluation.workloads.runner.audit import clear_samples
from evaluation.workloads.runner.backends import CLEAR_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.main_report import cleanup_verified, verify_environment
from evaluation.workloads.runner.run import read_graph
from evaluation.setup.experiment.readiness import validate_ready
from evaluation.checkpoint.rollout.diagnose import ARMS, PROGRESS_CHANGED, diagnose
from evaluation.checkpoint.rollout.readers import Reader, frames, frozen
from evaluation.workloads.common.replay.receipts import release_runtime, serial, verify


def ancestors(name, parents):
    while name:
        yield name
        name = parents[name]


def common_ancestor(names, parents):
    paths = [list(ancestors(parents[name], parents)) for name in names]
    return next((n for n in paths[0] if all(n in path for path in paths[1:])), None)


def counts(rows):
    """Each item has one frame per distinct reader, local to one observation."""
    k = Counter()
    b = i = 0
    for base, indexed in rows:
        check(len(base) == len(indexed) >= 2 and all(base) and all(indexed), "incomplete frame pair")
        k[len(base)] += 1
        b += len(set(base)) - 1
        i += len(set(indexed)) - 1
    n = sum(k.values())
    budget = sum((r - 1) * pages for r, pages in k.items())
    return dict(paired=n, pages_by_readers=dict(sorted(k.items())), bytes=n * PAGE,
                base_shared_mib=(budget - b) / 256 if n else None,
                I_shared_mib=(budget - i) / 256 if n else None,
                base_redundant_mib=b / 256 if n else None, I_redundant_mib=i / 256 if n else None,
                G_mib=(b - i) / 256 if n else None, eliminated=(b - i) / b if b else None)


def readers(sample):
    """A physical VM counts once even if its path serves several logical traces."""
    grouped = defaultdict(dict)
    owners = {}
    for name, pages in sample.items():
        for version, observation in pages.items():
            frame = observation[0]
            if frame:
                check(frame > 0 and owners.setdefault(frame, version) == version, "ambiguous host frame")
            grouped[version][name] = observation
    return {key: group for key, group in grouped.items() if len(group) > 1}


def _confirmed_clears(observations, parents):
    """The direct parent identifies a single actual clear, independent of I."""
    by_owner = defaultdict(set)
    for name, (_, route, status) in observations.items():
        if parents[name] and route == "refill" and status in ("cleared", "quiet_cleared"):
            by_owner[parents[name]].add(name)
    return {owner: readers for owner, readers in by_owner.items() if len(readers) >= 2}


def compare(samples, base, parents):
    """Match complete reader sets. Frame numbers never cross a run boundary."""
    def pair(observed, selected):
        left, right = observed[base], observed["I"]
        return [left[n][0] for n in selected], [right[n][0] for n in selected]

    needed = set().union(*(sample.keys() for sample in samples.values()))
    groups, rebuilt = defaultdict(list), defaultdict(list)
    unknown, unpaired_rebuild = Counter(), Counter()
    for version in sorted(needed):
        observed = {arm: sample.get(version, {}) for arm, sample in samples.items()}
        names = set().union(*(group.keys() for group in observed.values()))
        cut = common_ancestor(names, parents)
        check(cut and version[0] in ancestors(cut, parents), "readers lack a sealed common version")
        clears = _confirmed_clears(observed.get("D", {}), parents)
        if not all(group.keys() == names and all(row[0] for row in group.values())
                   for group in observed.values()):
            unknown[cut] += 1
            if clears:
                unpaired_rebuild.update(clears.keys())
                unpaired_rebuild[None] += 1
            continue

        full = pair(observed, names)
        groups[cut].append(full)
        if not clears:
            continue
        # Project the same readers onto every arm, including fallback frames.
        # Per-cut rows keep each clear separate. The graph counts the version
        # exactly once across all qualifying direct-child groups.
        single = len(clears) == 1
        if not single:
            clears[None] = set().union(*clears.values())
        for owner, selected in clears.items():
            b, i = full if selected == names else pair(observed, selected)
            mapped = all(observed["I"][n][1] == "mapped" for n in selected) and len(set(i)) == 1
            quiet = all(observed["D"][n][2] == "quiet_cleared" for n in selected)
            entry = b, i, mapped, quiet, single and selected == names
            rebuilt[owner].append(entry)
            if single:
                rebuilt[None].append(entry)

    def stats(entries, missing, owner):
        total = len(entries) + missing
        row = dict(candidates=total, unknown=missing, coverage=len(entries) / total if total else None,
                   **counts(entries))
        if "D" in samples:
            selected = rebuilt[owner]
            subset = counts(x[:2] for x in selected)
            eligible = subset["paired"] + unpaired_rebuild[owner]
            row["after_clear"] = dict(subset, candidates=eligible, unknown=unpaired_rebuild[owner],
                                      coverage=subset["paired"] / eligible if eligible else None)
            row["after_clear_mapped"] = counts(x[:2] for x in selected if x[2])
            row["after_clear_quiet"] = counts(x[:2] for x in selected if x[3])
            row["after_clear_all_readers"] = counts(x[:2] for x in selected if x[4])
        return row

    cuts = (groups.keys() | unknown.keys() | rebuilt.keys() | unpaired_rebuild.keys()) - {None}
    return dict(cuts={cut: stats(groups[cut], unknown[cut], cut) for cut in sorted(cuts)},
                graph=stats([entry for rows in groups.values() for entry in rows], sum(unknown.values()), None))


def aligned(runs, base, parents):
    common = sorted(set.intersection(*(set(run) for run in runs.values())))
    timeline = []
    for at in common:
        result = compare({arm: run[at] for arm, run in runs.items()}, base, parents)
        timeline.append(dict(progress=dict(at), **result))
    measured = [i for i, point in enumerate(timeline) if point["graph"]["paired"]]
    peak = max(measured, key=lambda i: timeline[i]["graph"]["G_mib"], default=None)
    return dict(observed={label: len(run) for label, run in runs.items()}, aligned=len(common),
                unaligned_page_observations={label: sum(len(run[at]) for at in run.keys() - set(common))
                                             for label, run in runs.items()},
                unaligned=len(set.union(*(set(run) for run in runs.values()))) - len(common),
                peak_index=peak, peak_G_mib=timeline[peak]["graph"]["G_mib"] if peak is not None else None,
                points=timeline)


def audit(batch, source, graph, label, manifest, *, on_versions=None):
    arm, switches = ARMS[label]
    folder = batch / "replay" / source.stem / arm
    target = json.loads((batch / "target.json").read_bytes())
    ready = validate_ready(batch, manifest, [(source.stem, label)], 20)
    raw = (folder / "result.json").read_bytes()
    result = json.loads(raw)
    check(result["status"] == "PASS" and cleanup_verified(result) and result["variant"] == arm
          and result["graph_id"] == graph["digest"] and result["wait"] == "zero"
          and result["switches"] == switches and not result["reclaim"] and result["fair"]
          and result["build_id"] == manifest["build_id"] and not result["pre_run_backing_resident_bytes"]
          and result["require_prepared"] and result["prepared_cache_verified"] and result["image_cache_reused"]
          and int(result["memory_limits"]["memory.max"]) == 12 * GIB
          and int(result["memory_limits"]["memory.swap.max"]) == 0
          and not any(result[k][n] for k in ("cg_events", "memory_events") for n in ("max", "oom", "oom_kill"))
          and verify_environment(folder, graph, target, result) == CLEAR_BUILD, "unexpected diagnostic run")
    controls = verify(folder, manifest, graph, target, ready, result)
    events = result["events"]
    proof = (folder / "observations.json").read_bytes()
    evidence = json.loads(proof)
    check(sha256(proof).hexdigest() == events[0]["observations_sha256"]
          and evidence["run_id"] == result["run_id"] and evidence["graph"] == graph["digest"],
          "mixed or changed observation evidence")
    module = manifest["standard_kvm"]["file_rq_sha256"]
    points, summary = observe(folder, graph, events, evidence, module, label, on_versions=on_versions)
    if "trigger_policy" in evidence:
        check(evidence["trigger_policy"] == "latest-pending-v1" and type(evidence.get("superseded")) is int
              and evidence["superseded"] >= 0, "invalid observation policy")
        summary.update(trigger_policy=evidence["trigger_policy"], superseded=evidence["superseded"])
    for name, row in clear_samples(result).items():
        cleared = summary["cuts"][name]["clear"].get("cleared", 0)
        check(cleared <= row["cleared"], "more observed removals than guest clear successes")
    return points, dict(result_sha256=sha256(raw).hexdigest(), **controls, **summary)


def observe(folder, graph, events, evidence, module, label, *, on_versions=None):
    paths = {p["id"]: p for wave in graph["waves"] for p in wave["paths"]}
    snapshots = {e["branch_id"]: e["dax"]["capture"] for e in events if e["kind"] == "SNAPSHOT"}
    check(snapshots.keys() == evidence["layouts"].keys() and paths.keys() == evidence["metadata"].keys(),
          "missing or extra branch")
    indexed = label == "I"
    checks, per_path = {}, defaultdict(list)
    waves = {p["id"]: i for i, w in enumerate(graph["waves"]) for p in w["paths"]}
    commands = {e["event_id"]: e for e in events if e["kind"] in ("TOOL", "SCORE", "ARTIFACT", "VERIFY")}
    revision = evidence.get("progress_version", 1)
    check(revision == 2 or (revision == 1 and graph.get("origin") not in ("codex-cli", "epcc-flash")),
          "missing or unknown feedback timing protocol")
    moved = 0
    for event, sample in evidence["shots"].items():
        owner = commands[event]["branch_id"]
        if sample is None:
            continue
        if sample == PROGRESS_CHANGED:
            moved += 1
            continue
        check(owner in sample and len(sample) >= 2 and all(waves[n] == waves[owner] for n in sample),
              "unknown trigger or mixed wave")
        if revision == 2:
            check(len({tuple(shot["window_ns"]) for shot in sample.values()}) == 1,
                  "different observation windows for one progress vector")
        point = tuple(sorted((n, shot["progress"]) for n, shot in sample.items()))
        check(point not in checks, "duplicate observation")
        checks[point] = {}
        for n, shot in sample.items():
            per_path[n].append((shot["start"], shot["progress"], event, point, shot))

    cuts, statuses, actions, all_readers = {}, {}, {}, defaultdict(set)
    for name, path in paths.items():
        previous = path["parent"]
        meta, raw, proof = archive(folder, path, events, cuts[previous].cursor if previous else 0)
        check(meta["module_sha256"] == module and meta["run_id"] == evidence["run_id"]
              and proof["metadata_sha256"] == evidence["metadata"][name], "different probe or stream")
        if revision == 2:
            for op in meta["ops"]:
                event = commands[op["event_id"]]
                check(event["start_ns"] <= op["feedback_ns"] <= event["end_ns"], "feedback outside operation")
        reader = Reader(cuts.get(previous), meta, raw, indexed)
        for _, progress, event, at, shot in sorted(per_path[name], key=lambda r: (r[0], r[-1]["end"])):
            if commands[event]["branch_id"] == name:
                check(progress > 0 and meta["ops"][progress-1]["event_id"] == event, "wrong trigger")
            check(shot["mapped"] is (indexed and any(s["slot"] for s in snapshots[previous]["sources"]))
                  and shot["end"] <= (meta["before_save"] or meta["end"]), "changed sampling window")
            checks[at][name] = reader.sample(shot, *frames(folder, f"{name}-{event}", shot))
        reader.advance(meta["cut"] or meta["end"])
        actions[name] = reader.counts()
        for key in reader.tool:
            all_readers[reader.live[key][1]].add(name)
        if path["save"]:
            cap = snapshots[name]
            check(cap["handoff_enabled"] is indexed and cap["guest_root"]["incremental_dax"] is indexed,
                  "wrong snapshot controls")
            cuts[name], statuses[name] = frozen(name, meta, raw, evidence["layouts"][name], cap,
                                                reader, label == "D")
    # Across-time demand is separate from simultaneous reads.
    distribution = Counter()
    for version, names in all_readers.items():
        distribution[version[0], len(names) > 1] += 1
    for name, status in statuses.items():
        status.update(single_reader=distribution[name, False], multiple_readers=distribution[name, True])
    if on_versions is not None:
        # Allow task-specific, offline attribution without repeating the event scan.
        on_versions(label, evidence["layouts"], cuts, all_readers)
    return ({at: readers(group) for at, group in checks.items()},
            dict(cuts=statuses, operations=actions, triggers=len(evidence["shots"]), completed=len(checks),
                 progress_version=revision, progress_changed=moved if revision == 2 else None))


def report(source, batches, manifest, *, run=False):
    graph = read_graph(source)
    check(build_identity(manifest) == manifest["build_id"] and manifest["standard_kvm"]["build"] == CLEAR_BUILD,
          "unexpected diagnostic build")
    parents = {p["id"]: p["parent"] for w in graph["waves"] for p in w["paths"]}
    samples, runs = {}, {}
    for label, batch in zip(ARMS, batches, strict=True):
        fresh = run and not batch.exists()
        if fresh:
            asyncio.run(diagnose(batch.parent / "seed", batch, label, source))
        samples[label], runs[label] = audit(batch, source, graph, label, manifest)
        serial(runs.values())
        check(len({r["backing"] for r in runs.values()}) == 1, "different image backing")
        if fresh:
            release_runtime(batch / "replay" / source.stem / ARMS[label][0], runs[label])
    branches = [name for name, n in Counter(parents.values()).items() if name and n >= 2]
    return dict(graph=graph["digest"], build=manifest["build_id"], runs=runs, branches=branches,
                comparisons={b: aligned({b: samples[b], "I": samples["I"]}, b, parents) for b in "SD"},
                intersection={b: aligned(samples, b, parents) for b in "SD"})


SUBSETS = ("after_clear", "after_clear_mapped", "after_clear_quiet", "after_clear_all_readers")


def table(report):
    """Flatten both sampling frames without counting any subset twice."""
    for scope in ("comparisons", "intersection"):
        for base, group in report[scope].items():
            common = dict(digest=report["graph"], scope=scope, baseline=base,
                          aligned=group["aligned"], unaligned=group["unaligned"],
                          **{"unaligned_" + k: v for k, v in group["unaligned_page_observations"].items()})
            missing = set(report.get("branches", ()))
            if not group["points"]:
                if report.get("branches") == []:
                    yield dict(**common, cut="graph", subset="all", G_mib=0, paired=0,
                               bytes=0, status="no_fork")
                else:
                    yield dict(**common, cut="graph", subset="all", status="unaligned")
            for n, point in enumerate(group["points"]):
                missing.difference_update(point["cuts"])
                progress = " ".join(f"{k}={v}" for k, v in point["progress"].items())
                for cut, data in (("graph", point["graph"]), *point["cuts"].items()):
                    for subset in ("all", *SUBSETS):
                        if subset != "all" and subset not in data:
                            continue
                        values = dict(data) if subset == "all" else dict(data[subset])
                        for field in SUBSETS:
                            values.pop(field, None)
                        by_count = values.pop("pages_by_readers")
                        yield dict(**common, point=n, progress=progress, cut=cut, subset=subset,
                                   status="paired" if values["paired"] else "no_observed_pair",
                                   graph_peak=int(n == group["peak_index"] and cut == "graph" and subset == "all"),
                                   pages_by_readers=" ".join(f"{k}={v}" for k, v in by_count.items()), **values)
            for cut in sorted(missing):
                yield dict(**common, cut=cut, subset="all", status="no_observed_pair")


def export(report, path):
    rows = list(table(report))
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open("x", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("graph", type=Path)
    parser.add_argument("batches", nargs=3, type=Path, help="S D I diagnostic batches in that order")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--table", type=Path, help="also write a new CSV file")
    args = parser.parse_args()
    manifest = args.manifest or args.batches[0].parent / "manifest.json"
    result = report(args.graph, args.batches, json.loads(manifest.read_bytes()))
    if args.table:
        export(result, args.table)
    print(json.dumps(result, indent=2, sort_keys=True))
