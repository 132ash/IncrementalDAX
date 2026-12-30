"""Appended to guest.py for the independent disjoint-write diagnostic."""
import os

if __package__:
    from .guest import PAGE, ROOT, SIZE, create, data

CASES = ("auto1", "auto2", "advice1", "advice2")


def gap_seed():
    return {name: create(name, data(name)) for name in CASES}


def gap_body(name, writer):
    body = bytearray(data(name))
    edits = (0, 96)[:int(name[-1])] if writer else ()
    for page in edits:
        body[page * PAGE] ^= 1
    return body, edits


def gap_edit(writer):
    for name in CASES:
        body, edits = gap_body(name, writer)
        if edits:
            with open(ROOT + name, "r+b", buffering=0) as f:
                for page in edits:
                    pos = page * PAGE
                    assert os.pwrite(f.fileno(), body[pos:pos+1], pos) == 1
    return True


def gap_lookahead(writer):
    for name in CASES:
        with open(ROOT + name, "rb", buffering=0) as f:
            if name.startswith("advice"):
                os.posix_fadvise(f.fileno(), 0, SIZE, os.POSIX_FADV_WILLNEED)
            else:
                body, _ = gap_body(name, writer)
                assert f.read(16 * PAGE) == body[:16 * PAGE]
    return True


def gap_validate(writer):
    for name in CASES:
        body, _ = gap_body(name, writer)
        with open(ROOT + name, "rb", buffering=0) as f:
            assert f.read() == body
    return True
