"""Public receipt reconciliation. No private digests or VM dependencies."""
from importlib import import_module
from pathlib import Path

o = import_module("improvements.history-reuse.scripts.observations")
ARCHIVE = Path(__file__).resolve().parents[1] / "archive"


def table(name):
    return o.read_csv(ARCHIVE / (name + ".csv"))


def key(row):
    return row["batch"], row["graph"], row["branch"]


def test_saved_and_unsaved_counts_and_old_denominators():
    roots = table("roots")
    ref = {r["branch"]: r for r in o.read_csv(o.PROOFS / "writers/roots.csv")}
    for wave in table("coverage"):
        saved = [r for r in roots if all(r[k] == wave[k] for k in ("batch", "graph", "wave"))]
        assert len(saved) == int(wave["saved"]) == int(wave["paths"]) - int(wave["unsaved"])
    for r in roots:
        assert int(r["mapped"]) == int(r["outside"]) + int(r["zero"]) + int(r["pages"])
        assert int(r["outside"]) >= int(r["tail_pages"])
        assert int(r["pages"]) == int(r["unique_pages"]) + int(r["local"])
        if r["batch"] == "writers":
            assert r["pages"] == ref[r["branch"]]["nonzero"]
            profiles = [a for a in table("writers") if key(a) == key(r)]
            for col in ("pages", "whole", "best", "anywhere", "dax", "anywhere_dax"):
                assert sum(int(a[col] or 0) for a in profiles) == int(r[col] or 0)
        if not r["parent"]:
            assert r["whole"] == r["best"] == r["anywhere"] == ""
            continue
        assert int(r["whole"]) <= int(r["best"]) <= int(r["aligned"]) <= int(r["anywhere"])
        assert int(r["same_lba"]) <= int(r["anywhere"]) <= int(r["pages"])


def test_same_page_pool_and_manifest_limits_for_all_trials():
    roots = {key(r): r for r in table("roots") if r["parent"] and r["batch"] != "content"}
    fixed = table("segments")
    variable = table("selectors")
    for k, r in roots.items():
        controls = [a for a in fixed if key(a) == k]
        rows = [a for a in variable if key(a) == k]
        assert len(controls) == 12 and len(rows) == 8
        for a in controls:
            assert a["pages"] == r["pages"] and a["possible"] == r["anywhere"]
            assert int(a["hits"]) <= int(a["possible"])
        for a in rows:
            assert int(a["hits"]) + int(a["miss_none"]) + int(a["miss_choice"]) == int(r["best"])
            assert int(a["manifests"]) <= int(a["queries"]) * int(a["limit"])
            if a["mode"] == "whole":
                assert a["hits"] == r["whole"]
            if a["mode"] == "sample":
                assert {b["index_bytes"] for b in controls if b["rate"] == a["rate"]} == {a["index_bytes"]}
                assert int(a["lba_bytes"]) <= int(a["manifest_bytes"])
                assert int(a["lba_hits"]) <= int(r["anywhere"])
                if a.get("lba1024_hits"):
                    assert a["limit"] == "1" and a["batch"] == "writers"
                    assert int(a["lba1024_bytes"]) == int(a["manifest_bytes"])
                    assert int(a["lba1024_hits"]) <= int(r["anywhere"])
