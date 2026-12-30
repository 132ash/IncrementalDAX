"""Verify the published Maven example and recompute its headline ranges without a VM."""
import argparse
from collections import Counter, defaultdict
import csv
from hashlib import sha256
from pathlib import Path

BATCH = Path(__file__).resolve().parents[1] / "batches/tdBcsxQa"
DATA = BATCH / "rollout"
DEEP = BATCH.parent / "nZFxdK9O"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def index(rows, *keys):
    keyed = {tuple(row[k] for k in keys): row for row in rows}
    require(len(keyed) == len(rows), f"duplicate keys {keys}")
    return keyed


def check_tables(data, published):
    files = {p.name: sha256(p.read_bytes()).hexdigest() for p in data.glob("*.csv")}
    expected = {name: digest for digest, name in
                (line.split() for line in (published / "SHA256SUMS").read_text().splitlines())}
    require(files and files == expected, f"Maven {published.name} tables do not match the published checksums")


def table(data, name):
    with (data / (name + ".csv")).open(newline="") as f:
        return list(csv.DictReader(f))


def verify_deep(batch):
    """The t4 projection has a separate denominator from the three-graph example."""
    data, cache, latest = batch / "rollout", batch / "cache", batch / "latest"
    for folder in (data, cache, latest):
        check_tables(folder, DEEP / folder.name)
    status = table(data, "status")
    selected, = [r for r in status if r["selected"] == "1"]
    require(len(status) == 3 and selected["graph"] == "maven-rollout-tvcache"
            and selected["diagnostics"] == selected["timing"] == "verified"
            and all(r["diagnostics"] == r["timing"] == "excluded" for r in status if r != selected),
            "wrong scope for the deep comparison")
    digest = selected["digest"]
    paths, cuts = table(data, "projections"), table(data, "tree")
    require(len(paths) == len({p["omitted"] for p in paths}) == 8
            and {p["donor"] for p in paths} == {"t4"} and sum(int(p["tools"]) for p in paths) == 244
            and len({(p["artifact"], p["verdict"]) for p in paths}) == 1, "incorrect t4 projections")
    depths = Counter()
    for cut in cuts:
        depths[int(cut["depth"])] += int(cut["pairs_at_depth"])
    require(len(cuts) == 7 and depths == {4: 16, 19: 4, 20: 4, 28: 1, 29: 2, 30: 1},
            "changed distribution of deep forks")
    runs, diagnostics = table(data, "cost"), table(data, "diagnostics")
    require(all(r["digest"] == digest for r in paths + cuts + runs + diagnostics)
            and len({(r["build"], r["backing"]) for r in runs + diagnostics}) == 1
            and len({r["result_sha256"] for r in runs + diagnostics}) == 9, "unpaired deep runs")
    require("".join(r["variant"] for r in diagnostics) == "SDI"
            and "".join(r["variant"] for r in runs) == "SDIIDS", "wrong system order")
    by_arm = index(runs, "round", "variant")
    effects = index(table(data, "effects"), "round", "baseline")
    saves = table(data, "saves")
    for key, row in by_arm.items():
        require((row["ends"], row["passed"], row["calls"], row["saves"]) == ("8", "8", "85", "7")
                and all(row[k] == "0" for k in ("solo", "cap_hits", "oom", "oom_kill")), "invalid deep run")
        layers = [r for r in saves if (r["round"], r["variant"]) == key]
        require(len(layers) == 7 and abs(sum(float(r["ram_mib"]) for r in layers) - float(row["ram_mib"])) < 1e-5,
                "wrong RAM total")
        if key[1] != "I":
            target = by_arm[key[0], "I"]
            for metric in ("peak_gib", "ram_mib", "seconds", "concurrent_avg_gib"):
                pct = (float(target[metric]) / float(row[metric]) - 1) * 100
                require(abs(pct - float(effects[key][metric + "_pct"])) < .001, "deep effect mismatch")
    original, extra = table(cache, "receipts"), table(latest, "receipts")
    require({r["arm"]: r["result_sha256"] for r in original} ==
            {r["variant"]: r["result_sha256"] for r in diagnostics}, "different page evidence")
    require(all((r["graph"], r["digest"], r["build"], r["backing"]) ==
                (selected["graph"], digest, runs[0]["build"], runs[0]["backing"]) for r in original + extra)
            and len({r["result_sha256"] for r in runs + diagnostics + extra}) == 12
            and all(r["trigger_policy"] == "latest-pending-v1" for r in extra),
            "mixed page diagnostics")
    for folder, receipts in ((cache, original), (latest, extra)):
        points = {r["point"] for r in table(folder, "paired") if r["cut"] == r["family"] == r["subset"] == "all"}
        require("".join(r["arm"] for r in receipts) == "SDI" and
                all(int(r["aligned"]) == len(points) <= int(r["completed"]) for r in receipts),
                "wrong observation coverage")
    print(f"Maven batch {batch.name}  t4 deep tree, 28 pairs, 3 + 3 diagnostics, 6 timings")
    for key, row in sorted(effects.items()):
        print(f"  {key[0]} I/{key[1]}  peak {float(row['peak_gib_pct']):+.2f}%"
              f"  RAM {float(row['ram_mib_pct']):+.2f}%  time {float(row['seconds_pct']):+.2f}%")
    # At each eight-reader point, sum disjoint module versions, never time points.
    paired = table(latest, "paired")
    for total in paired:
        if not (total["cut"] == total["family"] == total["subset"] == "all"
                and len(total["progress"].split()) == 8):
            continue
        modules = [r for r in paired if r["point"] == total["point"] and r["subset"] == "all"
                   and r["family"] in ("log4j-api/target", "log4j-core/target")]
        candidates, matched = [sum(int(r[key]) for r in modules) for key in ("candidates", "paired")]
        require(matched + sum(int(r["unknown"]) for r in modules) == candidates,
                "incomplete target page accounting")
        values = [sum(float(r[arm + "_mib"]) for r in modules if int(r["paired"])) for arm in "SDI"]
        print(f"  point {total['point']}  target pages {matched}/{candidates}  redundant MiB S/D/I "
              + ("/".join(f"{value:.3f}" for value in values) if matched else "unknown"))


def verify(data):
    check_tables(data, DATA)

    def rows(name):
        return table(data, name)

    status = {r["graph"]: r["digest"] for r in rows("status") if r["diagnostics"] == r["timing"] == "verified"}
    tv = "maven-rollout-tvcache"
    require(len(status) == 3 and sum(int(r["solo_paths"]) for r in rows("status")) == 9, "incomplete graph set")
    for r in rows("sampling"):
        require((status[r["graph"]] != r["digest"]) == (r["graph"] == tv), "wrong controlled input")
    pairs = Counter()
    for r in rows("tree"):
        require(r["digest"] == status[tv], "wrong tree")
        pairs[int(r["depth"])] += int(r["pairs_at_depth"])
    require(pairs == {1: 15, 2: 12, 3: 1}, "wrong distribution of shared depths")

    for sheet in ("diagnostics", "versions", "operations", "sharing-peaks", "shared-at-peak"):
        require(all(status[r["graph"]] == r["digest"] for r in rows(sheet)), f"foreign graph in {sheet}")
    costs = rows("cost")
    keyed = index(costs, "graph", "round", "variant")
    effects = index(rows("effects"), "graph", "round", "baseline")
    require(len(rows("diagnostics")) == 9 and len(costs) == 72 and len(effects) == 48, "incomplete replay")
    intervals = index(rows("peak-timing"), "graph", "round", "variant")
    changes = defaultdict(list)
    for key, r in keyed.items():
        graph, rnd, arm = key
        require({"r1": "SDI", "r2": "IDS"}[rnd][int(r["position"])-1] == arm, "arm order changed")
        require(status[graph.split("-solo-")[0]] == r["source"], "wrong source")
        if r["solo"] == "0":
            point = intervals[key]
            require(r["result_sha256"] == point["result_sha256"]
                    and abs(int(point["peak_bytes"]) / 2**30 - float(r["peak_gib"])) < 1e-6, "peak mismatch")
            if graph.endswith("-patr") and arm in "SI":
                keys = ("first_save_start_ns", "previous_ns", "observed_ns", "first_save_end_ns", "first_fork_ns")
                times = [int(point[k]) for k in keys]
                require(times == sorted(times) and point["forks_started"] == "0", "peak outside first save")
        if arm == "I":
            continue
        other = keyed[graph, rnd, "I"]
        field = "suffix_avg_gib" if r["solo"] == "1" else "peak_gib"
        pct = (float(other[field]) / float(r[field]) - 1) * 100
        require(abs(pct - float(effects[key][field + "_pct"])) < .001, "effect mismatch")
        if r["solo"] == "1":
            if arm == "S":
                changes["solo mean I/S"].append(pct)
            continue
        changes["peak I/" + arm].append(pct)
        if arm == "S":
            for label, metric in (("peak D/S", "peak_gib"), ("read D/S", "read_mib")):
                changes[label].append((float(keyed[graph, rnd, "D"][metric]) / float(r[metric]) - 1) * 100)
    print("Maven  3 graphs, 28 trace pairs, 9 diagnostics, 18 graph and 54 solo timings")
    for name, series in changes.items():
        print(f"{name:<16} {min(series):+.2f}% .. {max(series):+.2f}%  n={len(series)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, help="recomputed Maven rollout tables")
    parser.add_argument("--deep", type=Path, help="recomputed deep batch containing rollout/, cache/ and latest/")
    args = parser.parse_args()
    if args.deep:
        verify_deep(args.deep)
        raise SystemExit(0)
    directory = args.directory
    if directory is None:
        check_tables(BATCH / "cache", BATCH / "cache")
        print(f"Maven batch {BATCH.name}  rollout and page cache tables")
    verify(directory or DATA)
    if directory is None:
        verify_deep(DEEP)
