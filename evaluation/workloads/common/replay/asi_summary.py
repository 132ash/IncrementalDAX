"""Verify the current BPO, PaTR and TVCache observations. Rebuild from closed receipts only with explicit raw access."""
import argparse
import csv
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from evaluation.workloads.common.graphs import corpus as catalog
from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.evidence import BUILDS
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import ASI_CAPS as CAPS
from . import asi, bpo

E2E = Path(__file__).resolve().parents[3] / "test1-e2e" / "bpo"
TABLES = ("cost.csv", "saves.csv", "memory.csv")
MEASURES = ("peak_gib", "avg_gib", "tool_mean_ms", "gib_s", "cap_gib")


def cell(row):
    """Publish one arm in peak, time-weighted mean, TOOL mean, area, cap order."""
    return " / ".join([*(f"{float(row[k]):.3f}" for k in MEASURES[:-1]), str(row["cap_gib"])])


def table(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def rebuild(name, dest, strategy="bpo"):
    if strategy != "bpo":
        base = catalog.execution(name)
        label = catalog.task(name) + "-rollout-" + strategy
        graph, rows, cuts, memory = asi.compare(base, None, label=label)
        meta = catalog.verify(name, graph=graph, strategy=strategy)
        batch = catalog.FOLLOWUPS[name]
        dest.mkdir()
        for row, mem in zip(rows, memory, strict=True):
            del row["source"]
            row["batch"] = mem["batch"] = batch
        for filename, data in zip(TABLES, (rows, cuts, memory), strict=True):
            dump(dest / filename, sorted(data, key=lambda r: "ASI".index(r["variant"])))
        record = dict(sample=meta["sample"], execution=dict.fromkeys(CAPS, batch), wait="zero",
                      swap_gib=0, vcpu=1, memory_mib=4096, bpo=catalog.verify(name)["digest"],
                      registration=graph["registration_digest"])
        (dest / "source.json").write_text(json.dumps(record, indent=2) + "\n")
        return meta
    return rebuild_bpo(name, dest)


def rebuild_bpo(name, dest):
    """Read the closed runs once. Keep the execution batch even for imported S/I pairs."""
    pair, upstream = catalog.origins(name)
    costs, saves, memory, batches = [], [], [], {}
    meta = None
    for base, variants in ((upstream, "A"), (pair, "SI")):
        graph, rows, cuts, readings = asi.compare(base, None, pair=variants == "SI")
        if meta is None:
            meta = catalog.verify(name, graph=graph)
        check(graph["digest"] == meta["digest"] and [r["variant"] for r in rows] == list(variants),
              "different input or systems")
        for row, mem in zip(rows, readings, strict=True):
            v = row["variant"]
            check(mem["cap_gib"] == CAPS[v], "different memory limit")
            batches[v] = mem["batch"]
            del row["source"]  # compare() already requires the frozen graph identity.
            costs.append(dict(row, cap_gib=CAPS[v], batch=mem["batch"]))
        saves.extend(cuts)
        memory.extend(readings)
    dest.mkdir()
    for filename, rows in zip(TABLES, (costs, saves, memory), strict=True):
        dump(dest / filename, rows)
    record = dict(sample=meta["sample"], si_registration=pair.name.split("-")[-1], execution=batches,
                  wait="zero", swap_gib=0, vcpu=1, memory_mib=4096)
    (dest / "source.json").write_text(json.dumps(record, indent=2) + "\n")
    return meta


def observations(folder, *, raw=False):
    name = folder.name
    strategy = folder.parent.name if folder.parent.name in ("patr", "tvcache") else "bpo"
    if raw:
        with TemporaryDirectory() as tmp:
            generated = Path(tmp) / name
            meta = rebuild(name, generated, strategy)
            for file in (*TABLES, "source.json"):
                check((generated / file).read_bytes() == (folder / file).read_bytes(), "different raw receipt")
    else:
        meta = catalog.verify(name, strategy=strategy)
    source = json.loads((folder / "source.json").read_bytes())
    sample, pair, upstream = catalog.SOURCES[name]
    check(source["sample"] == sample
          and (source["wait"], source["swap_gib"], source["vcpu"], source["memory_mib"]) == ("zero", 0, 1, 4096)
          and set(source["execution"]) == set(CAPS), "wrong registration")
    caps = CAPS
    if strategy == "bpo":
        check((source["si_registration"], source["execution"]["A"]) == (pair, upstream),
              "wrong BPO source")
    else:
        check(source["execution"] == dict.fromkeys(CAPS, catalog.FOLLOWUPS[name])
              and source["bpo"] == catalog.verify(name)["digest"], "wrong continuation")
        caps = dict.fromkeys(CAPS, asi.group_limit(name))
    costs, saves, memory = (table(folder / file) for file in TABLES)
    check([r["variant"] for r in costs] == [r["variant"] for r in memory] == list(CAPS),
          "expected one A, S and I")
    paths = [p for w in meta["waves"] for p in w["paths"]]
    cuts = [p["save"] for p in paths if p["save"]]
    counts = {p["id"]: p["tools"] for p in paths}
    passes = sum(p["passed"] for p in paths if not p["save"])
    check(len(saves) == len(cuts)*3 and len({(r["passed"], r["first_count"]) for r in costs}) == 1
          and costs[1]["backing"] == costs[2]["backing"], "wrong save, result or backing")
    for row, mem in zip(costs, memory, strict=True):
        v = row["variant"]
        check(row["batch"] == mem["batch"] == source["execution"][v] and row["digest"] == meta["digest"]
              and row["graph"] == meta["graph"] and mem["task"] == meta["task"]
              and row["build"] == (BUILDS["A"] if v == "A" else bpo.BUILD_ID), "wrong receipt")
        check(row["cap_gib"] == mem["cap_gib"] == str(caps[v]) and row["round"] == "r1"
              and row["peak_live"] == "4" and row["calls"] == mem["tools"] == str(sum(p["tools"] for p in paths))
              and row["ends"] == mem["terminal_count"] == str(len(paths) - len(cuts)) and int(row["passed"]) == passes
              and all(float(row[k]) == 0 for k in ("solo", "cap_hits", "oom", "oom_kill", "clear_ms",
                                                    "attempted", "cleared", "skipped", "resident")),
              "wrong budget, verdict or cache policy")
        check(all(row[k] == mem[k] and math.isfinite(float(row[k])) and float(row[k]) > 0
                  for k in ("seconds", "peak_gib", "gib_s"))
              and 0 < float(row["avg_gib"]) <= float(row["peak_gib"]) <= caps[v]
              and 0 < float(row["tool_mean_ms"]) <= 1000 * float(row["seconds"])
              and math.isclose(float(row["avg_gib"])*float(row["seconds"]), float(row["gib_s"]), abs_tol=0.001),
              "inconsistent memory window")
        check(mem["cap_hits"] == row["cap_hits"] and int(mem["host_pgscan"]) == 0 and
              all(1 <= int(mem[k + "_index"]) <= counts.get(mem[k + "_branch"], 0)
                  for k in ("top", "rise")) and int(mem["tool_read_bytes"]) == round(
                  float(row["tool_root_read_mib"]) * 2048) * 512, "different memory evidence")
        points = [r for r in saves if r["variant"] == v]
        check([r["cut"] for r in points] == cuts and len(points) == int(row["saves"])
              and all(p["graph"] == row["graph"] and p["round"] == row["round"] for p in points)
              and math.isclose(sum(float(p["snapshot_ms"]) for p in points),
                               float(row["checkpoint_sum_ms"]), abs_tol=1e-5)
              and math.isclose(sum(float(p["ram_mib"]) for p in points), float(row["ram_mib"]), abs_tol=1e-5),
              "different snapshot boundaries")
    return costs


def collect(names, *, raw=False):
    seen, result = set(), []
    for name in names:
        folders = [E2E]
        if name in catalog.FOLLOWUPS:
            folders.extend(E2E.parent / strategy for strategy in ("patr", "tvcache"))
        previous = None
        for folder in folders:
            rows = observations(folder / name, raw=raw)
            if folder != E2E:
                current = [r["backing"] for r in rows]
                check(previous is None or previous == current, "different images across follow-ups")
                previous = current
            for row in rows:
                check(row["result_sha256"] not in seen, "duplicate receipt")
                seen.add(row["result_sha256"])
                result.append(dict(task=name, **row))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("verify", "asi-summary", "asi-memory"))
    parser.add_argument("task", choices=catalog.SOURCES, nargs="?")
    parser.add_argument("--raw", action="store_true")
    args = parser.parse_args()
    names = [args.task] if args.task else list(catalog.SOURCES)
    rows = collect(names, raw=args.raw)
    if args.mode == "verify":
        print(f"verified {len(rows)//3} graphs, {len(rows)} observations")
        return
    if args.mode == "asi-memory":
        rows = [dict(r, task=name, strategy=policy) for name in names
                for policy in (("bpo", "patr", "tvcache") if name in catalog.FOLLOWUPS else ("bpo",))
                for r in table(E2E.parent / policy / name / "memory.csv")]
    fields = list(rows[0])
    if args.mode == "asi-summary":
        first = ("task", "graph", "variant", *MEASURES)
        fields = [*first, *(k for k in fields if k not in first)]
    writer = csv.DictWriter(sys.stdout, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)


if __name__ == "__main__":
    main()
