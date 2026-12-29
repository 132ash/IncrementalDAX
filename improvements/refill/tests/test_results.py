"""Keep the published observations tied to the right run and denominator."""
import json
from pathlib import Path

from evaluation.workloads.runner.policy import SMOKE
from evaluation.workloads.runner.run import read_graph


def read(file):
    return json.loads((Path(__file__).parents[1] / "results" / file).read_bytes())


def test_cost_and_diagnostics_are_disjoint_and_paired_by_digest():
    costs, pages = read("cost.json"), read("pages.json")
    assert [r["arm"] for r in costs] == ["S", "M", "I"]
    assert [(r["arm"], r["during"]) for r in pages] == [(a, w) for w in (False, True) for a in "SM"]
    assert {r["digest"] for r in costs} == {r["graph"] for r in pages} == {read_graph(SMOKE)["digest"]}
    assert len({r["build"] for r in costs + pages}) == 1
    assert len({r["result_sha256"] for r in costs + pages}) == len(costs + pages)
    assert costs[0]["backing_identity"] == costs[2]["backing_identity"] != costs[1]["backing_identity"]
    for row in pages:
        a, b = row["children"].values()
        assert a["demand"] + b["demand"] == row["union"] + row["both"]
        assert row["both"] <= row["union"] <= row["parent"]["eligible"]
        if not row["during"]:
            continue
        shots = read(f"during-{row['arm']}.json")
        assert shots["result_sha256"] == row["result_sha256"]
        assert len(shots["timeline"]) == shots["sweeps"] <= shots["tools"]
        union = shots["union"]
        for key, n in union.items():
            counts = [x[key] for x in shots["timeline"]]
            assert max(counts) <= n <= sum(counts)
        for kind in ("same", "distinct"):
            assert shots["inherited_then_" + kind] <= min(union["inherited_same"], union["rebuilt_" + kind])
        total = row["both_refilled" if row["arm"] == "S" else "both_dax_copied"]["pages"]
        assert union["rebuilt_distinct"] + union["rebuilt_same"] <= total
