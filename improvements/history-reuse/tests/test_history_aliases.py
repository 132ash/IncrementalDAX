"""An existing source slot is neither a unique page nor a stable identity."""
from importlib import import_module
from types import SimpleNamespace

import pytest

a = import_module("improvements.history-reuse.scripts.aliases")
o = import_module("improvements.history-reuse.scripts.observations")


def test_retained_offsets_and_duplicate_logical_hits(monkeypatch):
    base = dict(identity=[1, 1], generation="base")
    old = dict(identity=[1, 2], generation="old")
    new = dict(identity=[1, 2], generation="new")
    roots = {"p": dict(sources=[base, old]), "c": dict(sources=[base, new, old])}
    # a has one retained target, b has one retained and one absent.
    # c has two absent targets for four hits. d only matches a different generation in c.
    positions = (1, *((1 << 54) + i for i in range(1, 6)))
    parent = o.File((1, 1), 6*4096, b"", tuple("abbccd"), (), positions, (), b"")
    hashes = (*"abbccccdxa", o.measure.ZERO)
    child = o.File((2, 1), 11*4096, b"", hashes, tuple(range(11)), (),
                   (*range(9), 10), b"")
    catalog = SimpleNamespace(trace=None, files={"p": [parent], "c": [child]}, roots=roots)

    def walk(root, trace, *, visitors):
        visitors[0](0, 8, 8)
        visitors[1](8, 40, 8)
        visitors[2](16, 8, 3)
        visitors[2](19, 11, 5)

    monkeypatch.setattr(a, "offsets", walk)
    assert a.aliases(catalog, "p", "c") == dict(
        anywhere=8, unique_anywhere=4, offsets=6, retained=2, all_retained_hits=1,
        min_new_offsets=2, max_new_offsets=4, min_aliases=4)
    monkeypatch.setattr(a, "offsets", lambda root, trace, visitors: visitors[0](0, 8, 7))
    with pytest.raises(ValueError, match="complete C pages"):
        a.aliases(catalog, "p", "c")
