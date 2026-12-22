"""Unsealed branch observations use the same version and request rules as saved ones."""
from hashlib import sha256

import pytest

from evaluation.checkpoint.probes.branches import BranchCut
from evaluation.checkpoint.probes.stream import PAGE, RECORD
from evaluation.checkpoint.probes.writers import WRITER

START = 93
FILE = 5, 7
DIGEST = sha256(b"x" * PAGE).digest()
CONTEXT = WRITER.pack(b"python", 37, b"pyc", ord("@"))


def row(kind, off=0, size=0):
    return RECORD.pack(off, size, *FILE, 0, ord(kind))


def sample(kind, digest=DIGEST, valid=PAGE, eof=PAGE, links=1, off=0, size=PAGE):
    first = digest[:28] + ord("[").to_bytes(4, "little")
    second = RECORD.pack(eof, valid, links, 0, int.from_bytes(digest[28:], "little"), ord("]"))
    return first + second + row(kind, off, size if kind == "w" else 32)


def cut_for(data, *splits):
    end = START + len(data) // RECORD.size
    ops = []
    start = START
    for i, stop in enumerate([*(START + n for n in splits), end]):
        ops.append(dict(start=start, end=stop, kind="TOOL", index=i))
        start = stop
    return BranchCut(dict(start=START, end=end, missed=0, ops=ops))


WRITE = sample("w") + CONTEXT + row("W", 0, PAGE)
FLUSH = sample("b") + row("Q", 32, PAGE) + row("K", 32, PAGE)


def test_consume_across_commands_and_rewrite():
    rewrite = sample("w", valid=0, size=5) + CONTEXT + row("W", 0, 5)
    data = WRITE + FLUSH + row("R", 0, PAGE) + rewrite
    cut = cut_for(data, 5, 11)
    cut.consume(data, START + 5)
    page = cut.files[FILE][0]
    assert (page.digest, page.valid, page.links) == (DIGEST, PAGE, 1)
    assert not page.confirmed and cut.lengths[FILE] == PAGE
    assert page.actor == ("TOOL", 0, b"python", 37, b"pyc")
    cut.consume(data, START + 8)
    assert page.confirmed and not page.verified_io
    cut.consume(data, START + 11)
    assert page.verified_io and page.read > page.completed > page.success
    cut.consume(data, cut.end)
    assert not page.confirmed and not page.verified_io and not page.read
    assert page.digest is None and not page.valid and FILE not in cut.lengths
    assert page.mixed and cut.written[FILE] == cut.success[FILE] == PAGE + 5
    with pytest.raises(ValueError, match="cursor"):
        cut.consume(data, START)


def test_tail_length_and_unlinked_submission():
    tail = sha256(b"abc").digest()
    data = (sample("w", tail, 3, PAGE + 3, off=PAGE, size=3) + CONTEXT + row("W", PAGE, 3)
            + sample("b", tail, 3, PAGE + 3, links=0, off=1))
    cut = cut_for(data)
    cut.consume(data, cut.end)
    page = cut.files[FILE][1]
    assert page.confirmed and page.links == 0
    assert page.valid == 3 and page.digest == tail and cut.lengths[FILE] == PAGE + 3


@pytest.mark.parametrize("tag", "NTXHV")
def test_invalidating_a_file_drops_its_length_and_versions(tag):
    data = WRITE + row(tag)
    cut = cut_for(data)
    cut.consume(data, cut.end)
    assert FILE not in cut.lengths and FILE not in cut.files


def test_inconsistent_submission_is_rejected_and_missing_one_is_unknown():
    data = WRITE + sample("b", digest=bytes(32))
    with pytest.raises(ValueError, match="mismatch"):
        cut_for(data).consume(data, START + 8)
    data = WRITE + sample("b", valid=0)
    cut = cut_for(data)
    cut.consume(data, cut.end)
    assert not cut.files[FILE][0].confirmed


@pytest.mark.parametrize("data", [
    row("w", 0, PAGE), row("b"), row("]"), row("[") + row("W"),
    row("[") + row("]") + row("R"), sample("w", valid=10), sample("b", eof=5),
])
def test_missing_malformed_or_out_of_range_samples(data):
    cut = cut_for(data)
    with pytest.raises(ValueError, match="fingerprint"):
        cut.consume(data, cut.end)


@pytest.mark.parametrize("boundary", [1, 2, 4])
def test_sample_and_writer_records_cannot_cross_command_or_observation_boundary(boundary):
    cut = cut_for(WRITE, boundary)
    with pytest.raises(ValueError, match="split"):
        cut.consume(WRITE, cut.end)
    with pytest.raises(ValueError, match="split"):
        cut_for(WRITE).consume(WRITE, START + boundary)
