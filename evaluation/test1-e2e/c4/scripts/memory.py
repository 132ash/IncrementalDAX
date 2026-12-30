"""Attribute one audited, uninstrumented C4 BPO to non-overlapping phases."""

import argparse
import csv
import json
from hashlib import sha256
from itertools import pairwise
from math import isclose
from pathlib import Path

from evaluation.checkpoint.pages import discard_counts
from evaluation.workloads.common.replay import cost
from evaluation.workloads.common.replay.receipts import serial
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.run import approved_rollout, read_graph
from evaluation.workloads.runner.waves import memory_bins, memory_window

GRAPH = "c4-rollout-bpo"
READERS = ("b0p0", "b0p1", "b1p1")
FIELDS = ("anon", "file", "kernel", "file_mapped", "file_dirty", "shmem")
MIB = 2**20


def phases(events, end):
    def sel(kind, name):
        return sorted(
            [e for e in events if e["kind"] == kind and e["branch_id"].startswith(name)],
            key=lambda e: e["start_ns"],
        )

    first = [sel("TOOL", name)[0] for name in READERS]
    check(
        len(sel("TOOL", "trunk0")) == 5
        and len(sel("TOOL", "trunk1")) == 4
        and {e["branch_id"] for e in sel("TOOL", "b")} == set(READERS)
        and len(sel("FORK", "b")) == len(sel("VERIFY", "b")) == 4,
        "unexpected C4 BPO",
    )
    # Half-open phases start at the specified event in each individual run.
    spans = dict(
        pack=0,
        save5=sel("SNAPSHOT", "trunk0")[0]["start_ns"],
        tools6_9=sel("FORK", "trunk1")[0]["start_ns"],
        save9=sel("SNAPSHOT", "trunk1")[0]["start_ns"],
        tool10=sel("FORK", "trunk2")[0]["start_ns"],
        trunk_verify=sel("VERIFY", "trunk2")[0]["start_ns"],
        forks=sel("FORK", "b")[0]["start_ns"],
        first_overlap=max(e["start_ns"] for e in first),
        rest_tools=min(e["end_ns"] for e in first),
        after_tools=max(e["end_ns"] for e in sel("TOOL", "b")),
        retire=sel("RETIRE", "b")[0]["start_ns"],
        end=end,
    )
    check(all(x < y for x, y in pairwise(spans.values())), "missing phase or overlap")
    return spans


def components(samples, origin, spans):
    boundaries = list(spans.values())
    bins = memory_bins(samples, origin, boundaries)[1:-1]
    for field in FIELDS:
        series = [dict(s, memory_current=s["memory_stat"][field]) for s in samples]
        part = memory_bins(series, origin, boundaries)[1:-1]
        for row, item in zip(bins, part, strict=True):
            row[field] = item["gib_s"] * 1024
    rows = []
    for ((name, begin), (_, stop)), data in zip(pairwise(spans.items()), bins, strict=True):
        check(data["covered_ns"] == stop - begin, "incomplete time series")
        seconds = data["covered_ns"] / 1e9
        mean = data["gib_s"] * 1024 / seconds
        values = {k + "_mib": data[k] / seconds for k in FIELDS}
        rows.append(
            dict(
                phase=name,
                begin_s=begin / 1e9,
                end_s=stop / 1e9,
                seconds=seconds,
                samples=data["samples"],
                gib_s=data["gib_s"],
                avg_mib=mean,
                **values,
                residual_mib=mean - sum(values[k + "_mib"] for k in FIELDS[:3]),
                sampled_max_mib=data["peak_B"] / MIB if data["samples"] else None,
            )
        )
    return rows


def difference(base, indexed):
    """Positive saves memory-time. Split the product symmetrically, per phase."""
    check(base["phase"] == indexed["phase"], "unmatched phase")
    mb, mi = base["avg_mib"], indexed["avg_mib"]
    tb, ti = base["seconds"], indexed["seconds"]
    size = (mb - mi) * (tb + ti) / 2048
    duration = (tb - ti) * (mb + mi) / 2048
    total = base["gib_s"] - indexed["gib_s"]
    check(isclose(size + duration, total, abs_tol=1e-9), "unbalanced area")
    return dict(
        base=base["variant"],
        phase=base["phase"],
        saved_gib_s=total,
        mean_effect_gib_s=size,
        duration_effect_gib_s=duration,
        **{
            k: base[k] - indexed[k]
            for k in ("seconds", "avg_mib", "anon_mib", "file_mib", "kernel_mib", "residual_mib")
        },
    )


def snapshots(events, variant, cuts):
    cumulative = 0
    for snap, cut in zip((e for e in events if e["kind"] == "SNAPSHOT"), cuts, strict=True):
        name, timing, cap = snap["branch_id"], snap["timing"], snap["dax"]["capture"]
        check(name == cut["cut"], "unknown save")
        ack = None
        if variant == "I":
            # A fork inherits cumulative guest counters. Cross-check both
            # restored siblings and take the delta once per saved path.
            siblings = [
                e["branch_id"]
                for e in events
                if e["kind"] == "FORK" and e["parent_branch_id"] == name and e["branch_id"].startswith("b")
            ]
            observed = [
                discard_counts(e["guest_capabilities"]["native_cache"]["discard_counts"])
                for e in events
                if e["kind"] == "VERIFY" and e["branch_id"] in siblings
            ]
            check(len(observed) == 2 and observed[0] == observed[1], "inconsistent inherited counters")
            ack = observed[0]["acked"] - cumulative
            cumulative += ack
            check(0 <= ack <= cut["installed"], "inconsistent discard")
        yield dict(
            variant=variant,
            cut=name,
            snapshot_ms=cut["snapshot_ms"],
            cleared=cut.get("cleared"),
            candidates=cap["candidate_pages"],
            visited=cap["visited_inodes"],
            installed=cut["installed"],
            acked=ack,
            ram_layer_mib=cut["ram_mib"],
            resident_layers_mib=sum(item["resident"] for item in snap["ram_residency"]) / 256,
            **{k + "_mib": timing["ram_" + k + "_bytes"] / MIB for k in ("dirty", "discarded", "zeroed", "stream")},
        )


def extract(root, published, out):
    src = root / "frozen" / (GRAPH + ".json")
    graph = read_graph(src)
    check(src in approved_rollout(src, graph), "unapproved graph")
    with (published / "cost.csv").open() as file:
        original = [r for r in csv.DictReader(file) if r["graph"] == GRAPH]
    check([r["variant"] for r in original] == list("SDI"), "missing reference group")
    runs, rows, cuts, peaks = [], {}, [], []
    for reference in original:
        v = reference["variant"]
        arm = "C" if v == "I" else "S"
        batch = root / (GRAPH + "-r1-" + v)
        receipt, saves = cost.report(root, batch, GRAPH, arm, graph, "r1", v)
        check(
            all(
                str(round(x, 6) if isinstance(x, float) else x) == reference[k]
                for k, x in receipt.items()
                if x is not None
            ),
            "published costs do not match",
        )
        runs.append(receipt)
        folder = batch / "replay" / GRAPH / arm
        result = json.loads((folder / "result.json").read_bytes())
        data = (folder / "monitor/host-timeseries.jsonl").read_bytes()
        series = [json.loads(line) for line in data.splitlines()]
        window = memory_window(result, series)
        spans = phases(result["events"], result["elapsed_ns"])
        origin = result["rollout_start_monotonic_ns"]
        rows[v] = [dict(variant=v, **r) for r in components(series, origin, spans)]
        check(
            isclose(sum(r["gib_s"] for r in rows[v]), receipt["gib_s"], rel_tol=1e-12),
            "inconsistent graph integral",
        )
        cuts.extend(snapshots(result["events"], v, saves))
        i = next(i for i, s in enumerate(series) if s["memory_peak"] == result["memory_peak_bytes"])
        check(i > 0 and not window["peak_ambiguous"], "peak outside graph")
        for bound, item in (("before", series[i - 1]), ("after", series[i])):
            peaks.append(
                dict(
                    variant=v,
                    bound=bound,
                    result_sha256=receipt["result_sha256"],
                    series_sha256=sha256(data).hexdigest(),
                    peak_mib=window["peak_gib"] * 1024,
                    at_s=(item["monotonic_ns"] - origin) / 1e9,
                    current_mib=item["memory_current"] / MIB,
                    **{k + "_mib": item["memory_stat"][k] / MIB for k in FIELDS},
                )
            )
    serial(runs)
    delta = [difference(b, i) for v in "SD" for b, i in zip(rows[v], rows["I"], strict=True)]
    out.mkdir(exist_ok=True, parents=True)
    dump(out / "phases.csv", [row for group in rows.values() for row in group])
    dump(out / "differences.csv", delta)
    dump(out / "peak_bounds.csv", peaks)
    dump(out / "exports.csv", cuts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("formal", "published", "out"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    extract(args.formal, args.published, args.out)
