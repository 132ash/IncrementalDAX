"""Appended to guest.py in the two-branch EOF test."""
import os

if __package__:
    from .guest import PAGE, ROOT, create, data

# Direct writes keep these partial EOFs cold at the checkpoint.
TAILS = {"short": 1536, "cross": 3 * PAGE + 512, "pipe": 19 * PAGE + 3584}


def tail_bytes(name):
    size = TAILS[name]
    return data(name, size + PAGE)[:size]


def tail_seed():
    return {name: create(name, tail_bytes(name)) for name in TAILS}


def tail_read():
    for name in TAILS:
        body = tail_bytes(name)
        with open(ROOT + name, "rb", buffering=0) as f:
            fd = f.fileno()
            if name == "pipe":
                with open(ROOT + "dest", "xb", buffering=0) as out:
                    done = 0
                    while n := os.sendfile(out.fileno(), fd, None, len(body) + PAGE):
                        done += n
                    assert done == len(body)
                with open(ROOT + "dest", "rb") as dest:
                    assert dest.read() == body
            else:
                assert os.pread(fd, len(body) + PAGE, 0) == body
            assert os.pread(fd, PAGE, len(body)-17) == body[-17:]
            assert os.pread(fd, 1, len(body)) == b""
    return True


def tail_write(writer):
    for name in TAILS:
        body = tail_bytes(name)
        if writer:
            with open(ROOT + name, "r+b", buffering=0) as f:
                assert os.pwrite(f.fileno(), b"new", len(body)-3) == 3
            body = body[:-3] + b"new"
        with open(ROOT + name, "rb", buffering=0) as f:
            assert f.read() == body
    return True
