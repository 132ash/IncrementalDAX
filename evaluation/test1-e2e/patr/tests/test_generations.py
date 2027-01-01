"""Check the public parent chain and include pruned endpoints in the denominator."""
from evaluation.workloads.common.graphs import corpus
from evaluation.workloads.common.replay import asi_summary


def test_generations():
    for name in corpus.FOLLOWUPS:
        meta = corpus.verify(name, strategy="patr")
        rows = asi_summary.observations(asi_summary.E2E.parent / "patr" / name)
        parent, offset, ends = None, 0, 0
        for wave, boundary in zip(meta["waves"], meta["comparisons"], strict=True):
            assert wave["release"] == ([parent] if parent else [])
            assert all(p["parent"] == parent for p in wave["paths"])
            saves = [p for p in wave["paths"] if p["save"]]
            assert len(saves) <= 1
            for path in wave["paths"]:
                if path["save"]:
                    assert path["tools"] + offset == boundary
                else:
                    assert path["ending"] in ("prune", "submitted")
                    ends += 1
            parent = saves[0]["id"] if saves else None
            offset = boundary
        assert not parent and {int(r["ends"]) for r in rows} == {ends}
