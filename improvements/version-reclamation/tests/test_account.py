from importlib import import_module

import pytest

account = import_module("improvements.version-reclamation.scripts.account")


def test_discard_then_flush_and_rewrite():
    ops = [("D", 0, 24), ("F", 0, 0), ("A", 0, 8), ("D", 8, 8), ("W", 16, 8)]
    assert account.discarded(ops, 24) == ({0, 1, 2}, {1})
    with pytest.raises(ValueError, match="partial"):
        account.discarded([("D", 0, 7)], 24)


def test_missing_zero_cannot_be_a_hole(monkeypatch):
    def decode(root, directory, zero):
        zero(0, 7)
        zero(8, 8)
    monkeypatch.setattr(account, "offsets", decode)
    account.confirm_zero({"image_bytes": 8192}, None, {1})
    with pytest.raises(ValueError, match="explicit ZERO"):
        account.confirm_zero({"image_bytes": 8192}, None, {0})


def test_threshold_is_strict_and_sources_are_selected_before_relocation():
    source = dict(slot=1, sectors=30720, bytes=50 << 20)
    cap = dict(block_index=dict(compact_policy=dict(deferred=[])),
               compaction=dict(nodes_before=2, plan=dict(selected=[1]), pre_sources=[source]))
    with pytest.raises(ValueError, match="decision"):
        account.selection(cap)
    source["sectors"] -= 8
    assert account.selection(cap) == [1]


def test_moved_union_across_siblings(monkeypatch):
    monkeypatch.setattr(account, "selection", lambda c: [1])
    a, b = (0, (5, 10), "old"), (0, (5, 20), "new")
    cap = dict(previous_upper=dict(data=dict(identity=(5, 40))),
               compaction=dict(pre_sources=[dict(slot=1, identity=a[1], generation=a[2])]))
    origins, original = {a: frozenset(["p"])}, {a}
    for name in ("l", "r"):
        account.lineage(name, cap, {b: 1024}, origins, original)
    assert origins[b] == {"p"} and original == {a}
    origins[a] = frozenset(["other"])
    with pytest.raises(ValueError, match="provenance"):
        account.lineage("bad", cap, {b: 1024}, origins, original)


def test_formal_groups_include_only_one_first_receipt():
    run = dict(mode="off", diagnostic=0)
    assert not list(account.comparisons([run, dict(run, diagnostic=1)]))
    with pytest.raises(ValueError, match="duplicate"):
        list(account.comparisons([run, run]))


def test_hit_requires_a_distinct_publisher_of_the_same_output(monkeypatch):
    monkeypatch.setattr(account, "selection", lambda _: [1])
    old = dict(slot=1, identity=[5, 8], generation="p", bytes=2**28, sectors=8)
    monkeypatch.setattr(account, "allocations", lambda c: {(0, (5, c["out"]), "new"): 4096})

    def save(out, hit):
        compact = dict(pre_sources=[old], nodes_before=3, live_bytes=4096, zero_bytes=0,
                       reuse=dict(state="hit" if hit else "miss", reused_bytes=4096 if hit else 0),
                       read_bytes=0 if hit else 4096, copied_bytes=0 if hit else 4096)
        return dict(dax=dict(capture=dict(out=out, compaction=compact,
                         sources=[dict(identity=[5, out], live_bytes=4096)])))

    origins = {(0, (5, 8), "p"): {"parent"}}
    saves = dict(a=save(9, True), b=save(9, False))
    account.candidates({"candidates": []}, {}, 2, saves.keys(), saves, origins)
    saves["b"] = save(10, False)
    with pytest.raises(ValueError, match="committed sibling"):
        account.candidates({"candidates": []}, {}, 2, saves.keys(), saves, origins)
