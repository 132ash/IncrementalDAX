"""Recompute Maven file-page attribution and clean memory windows. No VM or model."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from evaluation.checkpoint.rollout.diagnose import ARMS
from evaluation.checkpoint.rollout.pages import _confirmed_clears, audit
from evaluation.workloads.common.graphs.rollout_inventory import approved
from evaluation.workloads.common.replay.cost import intervals
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.run import read_graph
from evaluation.workloads.runner.waves import memory_bins, memory_window
from .summarize import read, write
from .verify import DATA, index, verify


def fingerprints(base):
    """Use only labels common to all three TVCache runs. Never pair by content alone."""
    labels = defaultdict(list)
    for arm in "SDI":
        path = base / ("maven-rollout-tvcache-diag-" + arm) / "replay/maven-rollout-tvcache" / ARMS[arm][0]
        layouts = json.loads((path / "observations.json").read_bytes())["layouts"]
        for cut in ("n0", "n6"):
            labels[cut].append({(p, d) for _, _, p, d in layouts[cut]["versions"]})
    repo = set.intersection(*labels["n0"])
    jdk = {d for _, d in set.intersection(*labels["n6"])}
    check(repo and jdk and not jdk.intersection(d for _, d in repo), "ambiguous preparation files")
    return repo, jdk


def origin(version, anchors):
    cut, path, digest, _ = version
    repo, jdk = anchors
    if cut == "n0" or (cut in ("trunk0", "g0p0") and (path, digest) in repo):
        return "repo"
    if cut == "n6" or (cut in ("trunk0", "g0p0") and digest in jdk):
        return "jdk"
    return "other"


def copies(groups, names, parents):
    """Extra 4 KiB frames relative to one per version. Frame IDs stay inside each run."""
    families = len({parents[n] for n in names})
    row = Counter(pages=1, possible=len(names)-1, between=families-1)
    for arm, group in groups.items():
        extra = len({group[n][0] for n in names}) - 1
        row[arm] = extra
        # Sum of distinct frames per parent can count a frame more than once.
        # R = within + between - overlap, even for partial cross-parent sharing.
        separate = len({(parents[n], group[n][0]) for n in names})
        row["within_" + arm] = separate - families
        row["overlap_" + arm] = separate - (extra + 1)
        routes = {group[n][1] for n in names}
        if arm == "I" and routes == {"mapped"} and extra == 0:
            row["mapped"] = 1
        if arm == "S":
            if routes == {"inherited"}:
                row["inherited_S"] = extra
            elif routes == {"refill"}:
                row["refill_S"] = extra
        if arm == "D" and routes == {"refill"} and all(group[n][2] == "absent" for n in names):
            row["absent_D"] = extra
    return row


def aggregate(samples, parents, anchors):
    """Disjoint origin and width partitions, plus overlapping projections of confirmed clears."""
    counts = defaultdict(Counter)
    candidates = set().union(*(s.keys() for s in samples.values()))
    for version in candidates:
        groups = {arm: sample.get(version, {}) for arm, sample in samples.items()}
        names = groups["I"].keys()
        if not names or not all(group.keys() == names and all(v[0] for v in group.values())
                                for group in groups.values()):
            continue
        check(len(names) >= 2, "not a multi-reader version")
        values = copies(groups, names, parents)
        source = version[0] + "/" + origin(version, anchors)
        counts["all"].update(values)
        counts["origin/" + source].update(values)
        counts[f"width/{len(names)}"].update(values)

        clears = _confirmed_clears(groups.get("D", {}), parents)
        if not clears:
            continue
        selected = set().union(*clears.values())
        subset = copies(groups, selected, parents)
        if not subset["mapped"]:
            continue
        counts["cleared"].update(subset)
        counts["cleared/" + source].update(subset)
        for parent, siblings in clears.items():
            counts["siblings/" + parent].update(copies(groups, siblings, parents))
        if all(groups["D"][n][2] == "quiet_cleared" for n in selected):
            counts["quiet"].update(subset)
    return len(candidates), counts


def crosscheck(reference, graph, arms, point, progress, candidates, counts):
    """Reconcile every matched and unmatched point, including empty clear subsets."""
    scope = "intersection" if arms == "SDI" else "comparisons"
    for arm in arms[:-1]:
        subsets = {"all": "all"}
        if "D" in arms:
            subsets["cleared"] = "after_clear_mapped"
        for group, subset in subsets.items():
            row = reference.pop((graph, scope, arm, str(point), subset))
            values = counts.get(group, Counter())
            check(progress == row["progress"] and int(row["paired"]) == values["pages"]
                  and (group != "all" or int(row["candidates"]) == candidates), "changed paired pages")
            for k, field in [(arm, "base_redundant_mib"), ("I", "I_redundant_mib")]:
                check((not values["pages"] and row[field] == "") or
                      (values["pages"] and round(float(row[field])*256) == values[k]), "frame total mismatch")


def points(graph, runs, parents, anchors, reference):
    for arms in ("SI", "DI", "SDI"):
        common = sorted(set.intersection(*(set(runs[a]) for a in arms)))
        for point, at in enumerate(common):
            progress = " ".join(f"{k}={v}" for k, v in at)
            candidates, counts = aggregate({a: runs[a][at] for a in arms}, parents, anchors)
            crosscheck(reference, graph, arms, point, progress, candidates, counts)
            counts.setdefault("all", Counter())
            for group, c in sorted(counts.items()):
                row = dict(graph=graph, arms=arms, point=point, group=group,
                           progress=progress if group == "all" else "",
                           candidates=candidates if group == "all" else "", pages=c["pages"])
                for key in ("possible", "S", "D", "I", "mapped", "inherited_S", "refill_S", "absent_D",
                            "between", "within_S", "overlap_S", "within_D", "overlap_D", "within_I", "overlap_I"):
                    relevant = key[-1] not in "SDI" or key[-1] in arms
                    row[key] = c[key] if c["pages"] and relevant else None
                yield row


def monitor(folder, digest):
    raw = (folder / "result.json").read_bytes()
    check(sha256(raw).hexdigest() == digest, "monitor receipt mismatch")
    result = json.loads(raw)
    with (folder / "monitor/host-timeseries.jsonl").open() as stream:
        samples = [json.loads(line) for line in stream]
    return result, samples, memory_window(result, samples)


def pressure(folder, digest):
    """Join only samples inside the actual diagnostic probe interval. No interpolation."""
    result, samples, full = monitor(folder, digest)
    shots = json.loads((folder / "observations.json").read_bytes())["shots"]
    times = [(s["monotonic_ns"] - result["rollout_start_monotonic_ns"], s["memory_current"])
             for s in samples]
    ranges = {}
    for shot in shots.values():
        if not isinstance(shot, dict):
            continue
        at = tuple(sorted((n, v["progress"]) for n, v in shot.items()))
        start, end = next(iter(shot.values()))["window_ns"]
        check(0 <= start < end <= result["elapsed_ns"], "invalid observation time")
        inside = [m for t, m in times if start <= t < end]
        ranges[at] = dict(start_ns=start, end_ns=end, samples=len(inside),
                          sampled_gib=round(max(inside)/2**30, 6) if inside else None,
                          run_sampled_peak_gib=round(full["sampled_peak_gib"], 6))
    return ranges


def independent(graph, arm, run, ranges, timeline, *, categories=None):
    """Keep all arm-local observations, including the ones lost to progress matching.

    A page must have stable frames for all its observed readers in this arm.
    Maxima from different arms or origins cannot be subtracted or added.
    """
    check(run.keys() == ranges.keys(), "missing observation windows")
    stats = defaultdict(list)
    for at, sample in sorted(run.items()):
        rows = defaultdict(Counter)
        for version, group in sample.items():
            source = version[0] if categories is None else version[0] + "/" + categories[version[1]]
            local = rows[source]
            local["candidates"] += 1
            frames = {v[0] for v in group.values()}
            if not all(frames):
                continue
            local["pages"] += 1
            local["extra"] += len(frames) - 1
            local["possible"] += len(group) - 1
        rows["all"] = sum(rows.values(), Counter())
        total = rows["all"]
        timeline.append(dict(graph=graph, arm=arm, **ranges[at],
                             candidates=total["candidates"], pages=total["pages"],
                             extra=total["extra"] if total["pages"] else None))
        for cut, c in rows.items():
            stats[cut].append((at, c))
    for cut, group in sorted(stats.items()):
        valid = [(at, c) for at, c in group if c["pages"]]
        # Break ties (especially zero extra) in favour of more observed pages.
        at, peak = max(valid, key=lambda v: (v[1]["extra"], v[1]["pages"]), default=((), None))
        yield dict(graph=graph, arm=arm, origin=cut, completed=len(run), candidates_at=sum(
            bool(c["candidates"]) for _, c in group), measured_at=len(valid),
            duplicate_at=sum(c["extra"] > 0 for _, c in valid),
            progress=" ".join(f"{k}={v}" for k, v in at),
            **{k: peak[k] if peak else None for k in ("candidates", "pages", "possible", "extra")})


def diagnostics(base, local, timeline):
    manifest = json.loads((base / "manifest.json").read_bytes())
    pinned = index(read(DATA / "diagnostics.csv"), "graph", "variant")
    references = [r for r in read(base / "df/sharing.csv")
                  if r["cut"] == "graph" and r["subset"] in ("all", "after_clear_mapped")]
    reference = index(references, "graph", "scope", "baseline", "point", "subset")
    anchors = fingerprints(base)
    for source in approved(base, scope="maven"):
        graph = read_graph(source)
        parents = {p["id"]: p["parent"] for w in graph["waves"] for p in w["paths"]}
        runs = {}
        for arm in "SDI":
            batch = base / (source.stem + "-diag-" + arm)
            runs[arm], summary = audit(batch, source, graph, arm, manifest)
            row = pinned.pop((source.stem, arm))
            check(graph["digest"] == row["digest"] and summary["result_sha256"] == row["result_sha256"]
                  and manifest["build_id"] == row["build"], "diagnostic receipt mismatch")
            folder = batch / "replay" / source.stem / ARMS[arm][0]
            ranges = pressure(folder, row["result_sha256"])
            local.extend(independent(source.stem, arm, runs[arm], ranges, timeline))
        yield from points(source.stem, runs, parents, anchors, reference)
    check(not pinned and not reference, "incomplete diagnostic sweep")


def windows(result, samples):
    """Half-open windows on the clean cgroup series. Peak here is sampled memory.current."""
    origin, end = result["rollout_start_monotonic_ns"], result["elapsed_ns"]
    events = result["events"]
    first = min(e["start_ns"] for e in events if e["kind"] == "FORK")
    spans = list(intervals(events))
    check(0 < first < spans[0][0] <= spans[-1][0] <= end, "unexpected fork window")
    pre, post = memory_bins(samples, origin, [0, first, end])[1:3]
    bins = memory_bins(samples, origin, [t for t, _ in spans])[1:]
    overlap = [b for (_, n), b in zip(spans, bins, strict=True) if n >= 2]
    for label, selected in (("before", [pre]), ("after", [post]), ("overlap", overlap)):
        seconds = sum(b["covered_ns"] for b in selected) / 1e9
        area = sum(b["gib_s"] for b in selected)
        check(seconds > 0 and any(b["samples"] for b in selected), "empty time window")
        peak = max(selected, key=lambda b: b.get("peak_B", -1))
        yield dict(window=label, seconds=seconds, avg_gib=area / seconds, gib_s=area,
                   sampled_peak_gib=peak["peak_B"] / 2**30, sampled_peak_ns=peak["at_ns"])


def timing(base, data=DATA):
    for row in read(data / "cost.csv"):
        if row["solo"] != "0":
            continue
        label = "-".join(row[k] for k in ("graph", "round", "variant"))
        path, = (base / label / "replay" / row["graph"]).glob("*/result.json")
        result, samples, full = monitor(path.parent, row["result_sha256"])
        before, after, overlap = windows(result, samples)
        check(abs(full["gib_s"] - before["gib_s"] - after["gib_s"]) < 1e-7, "window sum mismatch")
        for new, key in [(full, "gib_s"), (full, "peak_gib"), (overlap, "seconds"),
                         (overlap, "avg_gib"), (overlap, "gib_s")]:
            field = key if new is full else "concurrent_" + ("s" if key == "seconds" else key)
            check(abs(float(row[field]) - new[key]) < 1e-6, "cost mismatch")
        for part in (before, after, overlap):
            yield dict(graph=row["graph"], round=row["round"], arm=row["variant"],
                       **{k: round(v, 6) if isinstance(v, float) else v for k, v in part.items()})


def export(base, out):
    verify(DATA)
    out.mkdir()
    write(out / "windows.csv", timing(base))
    local, timeline = [], []
    write(out / "paired.csv", diagnostics(base, local, timeline))
    write(out / "independent.csv", local)
    write(out / "pressure.csv", sorted(timeline, key=lambda r: (r["graph"], r["arm"], r["start_ns"])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, help="private Maven controlled directory including df/")
    parser.add_argument("out", type=Path, help="new directory for aggregate CSVs")
    args = parser.parse_args()
    export(args.base, args.out)
