"""Check the bulk build's staged guest independently of compiled objects."""
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from evaluation.setup import bulk_build, firstread_build, indexed_build, standard_build


def driver_files(staged):
    return {p.name: p.read_bytes() for p in staged.iterdir() if p.suffix in (".c", ".h", ".inc")}


def test_bulk_changes_only_hot_mmap(monkeypatch):
    original = firstread_build.PATCH
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        staged = indexed_build.driver(root)
        indexed = (staged / "standard_stream.inc").read_bytes()
        standard_build.apply(root, original)
        expected = driver_files(staged)

        # The buffered single-page path must still ignore a bulk marker.
        # Everything else in standard_advance must match the indexed guest.
        name = "standard_stream.inc"
        start = b"static void standard_advance("
        old = b"standard_next(old, epoch, index, stride, !!vma)"
        reset = (b"standard_next(!vma && (old & 1023) == STANDARD_BULK ? 0 : old,\n"
                 b"                         epoch, index, stride, !!vma)")
        advance = indexed[indexed.index(start):]
        assert advance.count(old) == 1 and expected[name].count(reset) == 1
        expected[name] = expected[name][:expected[name].index(start)] + advance.replace(old, reset)

        def stage(work, base):
            driver = indexed_build.driver(work)
            standard_build.apply(work, firstread_build.PATCH)
            assert driver_files(driver) == expected

        monkeypatch.setattr(firstread_build, "kernel", stage)
        bulk = root / "bulk"
        bulk.mkdir()
        bulk_build.kernel(bulk, {})
        assert firstread_build.PATCH == original


def test_failure_restores_parent_patch(monkeypatch):
    original = firstread_build.PATCH

    def stop(work, base):
        assert firstread_build.PATCH.parent == work
        raise RuntimeError("interrupted")

    monkeypatch.setattr(firstread_build, "kernel", stop)
    with TemporaryDirectory() as tmp, pytest.raises(RuntimeError, match="interrupted"):
        bulk_build.kernel(Path(tmp), {})
    assert firstread_build.PATCH == original
