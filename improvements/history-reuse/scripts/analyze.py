"""Recompute aggregate evidence from the historical C batches, without starting a VM."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from . import matches, observations, segments

INPUTS = (("writers", "ruff-patr-long"), ("branches", "django-patr"),
          ("branches", "django-tvcache"), ("branches", "ruff-bpo"), ("content", "ruff-patr-long"))


def analyze(batch, label, data, evidence=None):
    catalog, rows, graph, _ = data
    results = defaultdict(list)
    for row in rows:
        name, parent = row["branch"], row["parent"]
        files = catalog.files[name]
        old = catalog.files[parent] if parent else None
        children = [f for f in files if f.fresh]
        actors, reads = (evidence[0][name], evidence[1][name]) if evidence else (None, None)
        base = dict(batch=batch, graph=label, wave=row["wave"], parent=parent, branch=name)
        stats, profiles, opt = matches.bounds(old, children, actors, reads)
        check(stats["pages"] == row["nonzero"] == stats["unique_pages"] + row["local"],
              "denominator changed")
        results["roots"].append(dict(**base, mapped=row["mapped"], outside=row["outside"],
            catalog_files=len(files), catalog_bytes=sum(f.size for f in files),
            catalog_ranges=sum(len(f.hashes) // matches.RANGE for f in files),
            output_bytes=sum(f.size for f in children if matches.query(f)),
            **catalog.tails[name], zero=row["zero"], local=row["local"], **stats))
        results["writers"].extend(dict(**base, **r) for r in profiles)
        if old is None or batch == "content":
            continue
        previous = [e for f in old for e in f.entries(False)]
        current = [e for f in children for e in f.entries(True)]
        for r in segments.compare(previous, current):
            check(r["possible"] == stats["anywhere"], "different pools")
            results["segments"].append(dict(**base, **r))
        for r in matches.selectors(old, children, opt):
            check(r["anywhere"] <= stats["anywhere"] and r["union"] <= stats["aligned"]
                  and r["queries"] == stats["files"], "bad selection bounds")
            if r["mode"] == "sample":
                budget = r["manifest_bytes"] // segments.ENTRY
                block = segments.budgeted_lba(previous, current, r["rate"], budget)
                check(block["index_bytes"] == r["index_bytes"] and block["manifest_bytes"] <= r["manifest_bytes"],
                      "unequal retrieval budgets")
                r.update(lba_bytes=block["manifest_bytes"], lba_hits=block["hits"],
                         lba_manifests=block["manifests"], lba_neighbors=block["neighbors"])
                if batch == "writers" and r["limit"] == 1:
                    # One longer fixed segment control for the single-file comparison.
                    large = segments.budgeted_lba(previous, current, r["rate"], budget, width=1024)
                    check(large["index_bytes"] == r["index_bytes"] and large["manifest_bytes"] <= r["manifest_bytes"],
                          "unequal large-segment budgets")
                    r.update(lba1024_bytes=large["manifest_bytes"], lba1024_hits=large["hits"],
                             lba1024_manifests=large["manifests"], lba1024_neighbors=large["neighbors"])
            results["selectors"].append(dict(**base, **r))
    for i, wave in enumerate(graph["waves"]):
        stats = Counter()
        for p in wave["paths"]:
            stats["saved" if p["save"] else "unsaved"] += 1
            stats["initial"] += p["parent"] is None
        results["coverage"].append(dict(batch=batch, graph=label, wave=i, paths=len(wave["paths"]),
            initial=stats["initial"], saved=stats["saved"], unsaved=stats["unsaved"]))
    return results


def run(directory, batch, label):
    data = observations.collect(directory, batch, label)
    catalog, _, graph, result = data
    evidence = None
    if batch == "writers":
        evidence = observations.writers(directory / "replay" / label / "C", graph, result, catalog.roots)
    return analyze(batch, label, data, evidence)


def main(inputs, output):
    output.mkdir(exist_ok=False)
    tables = defaultdict(list)
    with ProcessPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run, inputs / batch, batch, label) for batch, label in INPUTS]
        for job in jobs:
            for name, rows in job.result().items():
                tables[name].extend(rows)
    for name, rows in tables.items():
        dump(output / (name + ".csv"), rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    main(args.inputs, args.output)
