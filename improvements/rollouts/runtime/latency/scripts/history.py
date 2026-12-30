"""Extend the published EPCC runs with host cache and complete C/R measurements."""
import argparse
import csv
from pathlib import Path
from statistics import geometric_mean

from evaluation.workloads.runner.events import check
from evaluation.workloads.runner.metrics import dump
from evaluation.workloads.runner.policy import AGENT_CAPS

ORIGINAL = Path(__file__).resolve().parents[3] / "controlled/llm/results/runs.csv"
EXTRA = ("page_cache_sampled_peak_gib", "page_cache_avg_gib", "page_cache_gib_s",
         "checkpoint_mean_ms", "restore_mean_ms")


def rows(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def extend(report):
    original = rows(ORIGINAL)
    expected = {r["result_sha256"]: r for r in original}
    check(len(original) == len(expected) == 4 * len(AGENT_CAPS), "incomplete published matrix")
    out = []
    for r in rows(report / "runs.csv"):
        old = expected.pop(r["result_sha256"], None)
        check(old and old["round"] == "r" + r["batch"] and r["page_cache_available"] == "1"
              and all(r[k] == old[k] for k in ("graph", "arm", "digest", "build"))
              and all(abs(float(r[k])-float(old[k])) <= 1.1e-6
                      for k in ("peak_gib", "avg_gib", "gib_s", "tool_mean_ms", "tool_p95_ms",
                                "first_p95_ms", "seconds"))
              and r["checkpoint_sum_ms"] == old["snapshot_sum_ms"] and r["restore_sum_ms"] == old["fork_sum_ms"],
              "unmatched published replay")
        out.append(dict(round=old["round"], graph=r["graph"], arm=r["arm"], result_sha256=r["result_sha256"],
                        **{key: float(r[key]) for key in EXTRA}))
    check(not expected and not (report / "failures.csv").exists(), "missing or extra attempts")
    return out


def summary(data):
    by_id = {(r["round"], r["graph"], r["arm"]): r for r in data}
    check(len(by_id) == len(data) == 4 * len(AGENT_CAPS), "missing or duplicate samples")
    code = {g for g in AGENT_CAPS if g.startswith(("xarray-", "django-"))}
    for graphs in (set(AGENT_CAPS) - code, code, set(AGENT_CAPS)):
        stats = dict(pairs=2 * len(graphs))
        for k in EXTRA:
            for arm in "SI":
                stats[arm + "_" + k] = geometric_mean(
                    float(by_id[rnd, graph, arm][k]) for rnd in ("r1", "r2") for graph in sorted(graphs))
            stats[k + "_pct"] = 100 * (stats["I_" + k] / stats["S_" + k] - 1)
        yield stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = extend(args.report)
    for stats in summary(data):
        print({k: round(v, 3) for k, v in stats.items()})
    dump(args.output, data)
