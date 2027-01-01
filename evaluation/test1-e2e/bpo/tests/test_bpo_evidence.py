"""All six public traces preserve the sampled trunk, the executable branches and their verdicts."""
import json
import shutil

import pytest

from evaluation.workloads.common.graphs import corpus as catalog


@pytest.mark.parametrize("task,trunk,cuts,branches", [
    ("maven", 37, [5, 17], [24, 32, 16, 12]),
    ("fasttext", 22, [16, 21], [2, 3, 1, 1]),
    ("c4", 10, [5, 9], [3, 3, 0, 1]),
    ("cython", 55, [16, 25], [26, 15, 16, 31]),
    ("xarray", 29, [23], [12, 8, 11, 4]),
    ("pdf", 74, [63, 69], [28, 26, 11, 7]),
])
def test_boundaries(task, trunk, cuts, branches):
    meta = catalog.verify(task)
    waves = meta["waves"]
    lengths = [w["paths"][0]["tools"] for w in waves[:-1]]
    assert sum(lengths) == trunk
    assert [sum(lengths[:i]) for i in range(1, len(lengths))] == cuts
    assert [p["tools"] for p in waves[-1]["paths"]] == branches
    assert [p["parent"] for p in waves[-1]["paths"]] == (
        ["trunk0"]*4 if task == "xarray" else ["trunk0"]*2 + ["trunk1"]*2)
    rows = catalog.trajectory(task)
    tools = [r for r in rows if r["kind"] == "TOOL"]
    assert sum(r["branch"].startswith("trunk") for r in tools) == trunk
    assert len(tools) == trunk + sum(branches)
    assert all(r["command"] and "original" not in r and "sampled_operation" not in r for r in rows)
    revised = [(r["branch"], r["step"]) for r in tools if "read_sectors" not in r]
    assert revised == {"cython": [("b1p0", 3)], "xarray": [("b0p2", 9)]}.get(task, [])
    if task == "cython":
        step, = [r for r in tools if (r["branch"], r["step"]) == ("b1p0", 3)]
        assert step["status"] == 0
        assert all(f"sed -n '1,{n}p'" in step["command"] for n in (80, 120))


def test_reject_changed_branch_or_empty_command(tmp_path):
    for rel in ("graphs/bpo/xarray.json", "trajectories/bpo/xarray.jsonl"):
        (tmp_path / rel).parent.mkdir(parents=True)
        shutil.copyfile(catalog.WORKLOADS / rel, tmp_path / rel)
    trace = tmp_path / "trajectories/bpo/xarray.jsonl"
    for key, val in (("branch", "other"), ("command", "")):
        rows = catalog.trajectory("xarray")
        rows[-1][key] = val
        trace.write_text("".join(json.dumps(r) + "\n" for r in rows))
        with pytest.raises(ValueError):
            catalog.verify("xarray", root=tmp_path)


def test_published_tables_match_costs():
    from decimal import Decimal, ROUND_HALF_UP
    from evaluation.workloads.common.replay import asi_summary as summary

    def values(file, name, count):
        lines = (summary.E2E / file).read_text().splitlines()
        row, = [line for line in lines if line.startswith("| [") and f"]({name}/" in line.split("|")[1]]
        return [item.strip() for item in row.split("|")[2:2+count]]

    def rounded(key, places):
        return [str(Decimal(row[key]).quantize(Decimal(places), rounding=ROUND_HALF_UP)) for row in rows]

    for name in catalog.SOURCES:
        rows = summary.observations(summary.E2E / name)
        main = values("README.md", name, 5)
        assert main[:3] == [summary.cell(row) for row in rows]
        assert main[3:] == [rows[0]["passed"] + "/5", " / ".join(rounded("seconds", "0.01"))]
        assert values("RESULTS.md", name, 6) == rounded("peak_gib", "0.001") + rounded("gib_s", "0.1")
