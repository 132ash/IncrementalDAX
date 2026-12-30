"""Attribute Maven TVCache diagnostic pages. Only --latest --run can launch new VMs."""
import argparse
import asyncio
from collections import Counter, defaultdict
from hashlib import sha256
import os
from pathlib import Path

from IDAX_sandbox.scripts.build_manifest import build_identity
from evaluation.checkpoint.rollout import pages
from evaluation.workloads.common.graphs.rollout_inventory import approved
from evaluation.workloads.common.replay.cost import read
from evaluation.workloads.common.replay.receipts import serial, release_runtime
from evaluation.workloads.runner.backends import CLEAR_BUILD
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.run import API_KEYS, read_graph
from evaluation.workloads.tasks.maven import deep, maven_prefix
from .page_cache import independent, pressure


def roots(graph):
    """Only the pinned donor's setup determines the project and JDK roots."""
    check(graph.get("control", {}).get("profile") == deep.PROFILE, "expected the verified deep Maven tree")
    cwd = graph["input"]["cwd"]
    setup = graph["waves"][0]["paths"][0]["ops"][2]["command"]
    jdk, = maven_prefix._JDK.finditer(setup)
    paths = {"/root/.m2/repository": "m2", jdk.group(2): "jdk"}
    for module in ("log4j-api", "log4j-core", "log4j-api-java9", "log4j-core-java9"):
        paths[f"{cwd}/{module}/target"] = module + "/target"
    return {sha256(path.encode()).hexdigest(): label for path, label in paths.items()}


def category(path, parents, directories):
    """Verify the path reaches the ext4 root. Missing evidence is not an 'other' file."""
    seen = set()
    label = "other"
    while path is not None:
        check(path in parents and path not in seen, "missing or cyclic directory evidence")
        seen.add(path)
        if path in directories:
            label = directories[path]
        path = parents[path]
    root = sha256(b"").hexdigest()
    check(root in seen and parents[root] is None, "unrooted directory evidence")
    return label


def creation(arm, layouts, cuts, readers, directories, labels):
    """Charge a page only at its creating cut. Demand here need not be concurrent."""
    for name, cut in cuts.items():
        parents = layouts[name].get("path_parents")
        check(parents is not None, "missing directory evidence in this diagnostic")
        totals, files = defaultdict(Counter), set()
        for key, (_, version) in cut.live.items():
            owner, path, digest, _ = version
            if owner != name:
                continue
            if (path, digest) not in files:
                family = category(path, parents, directories)
                check(labels.setdefault(path, family) == family, "different class for the same path")
                files.add((path, digest))
                totals[family]["new_files"] += 1
            family = labels[path]
            c = totals[family]
            c["new"] += 1
            count = len(readers.get(version, ()))
            c["single_reader"] += count == 1
            c["multiple_readers"] += count >= 2
            c["cleared_here"] += cut.status.get(key) == "cleared"
        for family, c in sorted(totals.items()):
            yield dict(arm=arm, cut=name, family=family, **c)


def point_rows(runs, parents, labels):
    """Partition one aligned point at a time. Clear subsets overlap the full sample."""
    common = sorted(set.intersection(*(set(run) for run in runs.values())))
    for point, at in enumerate(common):
        groups = defaultdict(lambda: {arm: {} for arm in runs})
        groups["all", "all"] = {arm: run[at] for arm, run in runs.items()}
        for arm, sample in groups["all", "all"].items():
            for version, readers in sample.items():
                groups[version[0], labels[version[1]]][arm][version] = readers
        for (cut, family), group in sorted(groups.items()):
            s, d = [pages.compare(group, baseline, parents)["graph"] for baseline in "SD"]
            for subset in ("all", "after_clear", "after_clear_mapped"):
                left, right = (s, d) if subset == "all" else (s[subset], d[subset])
                check(left["paired"] == right["paired"] and left["I_redundant_mib"] == right["I_redundant_mib"],
                      "unmatched three-way page set")
                yield dict(point=point, progress=" ".join(f"{n}={v}" for n, v in at),
                           cut=cut, family=family, subset=subset, candidates=right.get("candidates"),
                           unknown=right.get("unknown"), coverage=right.get("coverage"), paired=right["paired"],
                           S_mib=left["base_redundant_mib"], D_mib=right["base_redundant_mib"],
                           I_mib=right["I_redundant_mib"], G_S_mib=left["G_mib"], G_D_mib=right["G_mib"])


def export(base, output, *, latest=False, run=False):
    check(not any(os.environ.get(key) for key in (*API_KEYS, "CODEX_HOME")),
          "remove model credentials before diagnostic replay")
    check(not run or latest, "only the independent latest-trigger diagnostic can be started here")
    check(not output.exists() and output == output.resolve()
          and not output.is_relative_to(Path(__file__).resolve().parents[4]), "expected a fresh private output")
    source, = [p for p in approved(base, scope="maven") if p.stem == "maven-rollout-tvcache"]
    graph = read_graph(source)
    directories = roots(graph)
    manifest = read(base / "manifest.json")
    check(build_identity(manifest) == manifest["build_id"] and manifest["standard_kvm"]["build"] == CLEAR_BUILD,
          "unexpected diagnostic build")
    parents = {p["id"]: p["parent"] for w in graph["waves"] for p in w["paths"]}
    samples, labels, summaries = {}, {}, {}
    created, local, timeline = [], [], []

    def collect(arm, layouts, cuts, readers):
        created.extend(creation(arm, layouts, cuts, readers, directories, labels))

    for arm, (variant, _) in pages.ARMS.items():
        batch = base / (source.stem + ("-latest-" if latest else "-diag-") + arm)
        fresh = run and not batch.exists()
        if fresh:
            asyncio.run(pages.diagnose(base / "seed", batch, arm, source, latest=True))
        samples[arm], row = pages.audit(batch, source, graph, arm, manifest, on_versions=collect)
        check(row.get("trigger_policy") == ("latest-pending-v1" if latest else None),
              "different diagnostic trigger policy")
        summaries[arm] = row
        serial(summaries.values())
        check(row["backing"] == summaries["S"]["backing"], "different diagnostic backing")
        for cut, counts in row["cuts"].items():
            part = [r for r in created if r["arm"] == arm and r["cut"] == cut]
            for key in ("new", "new_files", "single_reader", "multiple_readers"):
                check(sum(r[key] for r in part) == counts[key], "incorrect attribution by creating cut")
        folder = batch / "replay" / source.stem / variant
        ranges = pressure(folder, row["result_sha256"])
        local.extend(independent(source.stem, arm, samples[arm], ranges, timeline, categories=labels))
        if fresh:
            release_runtime(folder, row)
    paired = list(point_rows(samples, parents, labels))
    aligned = len({r["point"] for r in paired})
    receipts = [dict(graph=source.stem, digest=graph["digest"], build=manifest["build_id"], backing=row["backing"], arm=arm,
                     result_sha256=row["result_sha256"], triggers=row["triggers"], completed=row["completed"],
                     progress_changed=row["progress_changed"], aligned=aligned,
                     **({k: row[k] for k in ("trigger_policy", "superseded")} if latest else {}))
                for arm, row in summaries.items()]
    output.mkdir(mode=0o700)
    for name, rows in (("receipts", receipts), ("created", created), ("paired", paired),
                       ("independent", local), ("pressure", timeline)):
        dump(output / (name + ".csv"), rows)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--latest", action="store_true", help="audit the independent latest-trigger diagnostic")
    parser.add_argument("--run", action="store_true", help="start missing latest-trigger diagnostics")
    args = parser.parse_args()
    export(args.base.resolve(strict=True), args.output, latest=args.latest, run=args.run)
