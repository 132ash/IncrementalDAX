"""Run on the guest with no cache drops, sleeps or extra reads."""
import ctypes
import fcntl
import hashlib
import json
import mmap
import os
import struct
import time

PAGE = 4096
SIZE = 256 * PAGE
ROOT = "/testbed/.idax-ra-"
SEALED = ("fadvise", "madvise", "readahead", "mixed", "sparse")


def data(name, size=SIZE):
    return b"".join(hashlib.sha256((name + str(i)).encode()).digest() * 128
                    for i in range(size // PAGE))


def create(name, body):
    fd = os.open(ROOT + name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_DIRECT, 0o600)
    try:
        with mmap.mmap(-1, len(body)) as buf:
            buf[:] = body
            ranges = [(0, len(body))] if name != "sparse" else [(0, 16*PAGE), (32*PAGE, SIZE)]
            for start, end in ranges:
                assert os.pwrite(fd, memoryview(buf)[start:end], start) == end - start
        st = os.fstat(fd)
        assert st.st_dev == os.stat("/dev/vdb").st_rdev and st.st_size == len(body)
        return [st.st_ino, struct.unpack_from("I", fcntl.ioctl(fd, 0x80087601, bytes(8)))[0]]
    finally:
        os.close(fd)


def prepare():
    return {name: create(name, data(name)) for name in SEALED}


def inspect(writer):
    def batches():
        return struct.unpack("8Q", fcntl.ioctl(ctrl, 0x8040492f, bytes(64)))[3]

    def io():
        with open("/sys/block/vdb/stat") as f:
            return int(f.read().split()[0])

    ctrl = os.open("/dev/idax-control", os.O_RDONLY)
    result = {}
    for name in SEALED:
        expected = bytearray(data(name))
        with open(ROOT + name, "r+b", buffering=0) as f:
            fd = f.fileno()
            if name == "sparse":
                expected[16*PAGE:32*PAGE] = bytes(16*PAGE)
            if name == "mixed" and writer:
                pos = 73 * PAGE + 13
                assert os.pwrite(fd, b"edit", pos) == 4
                expected[pos:pos+4] = b"edit"
            if name == "madvise":
                with mmap.mmap(fd, SIZE, mmap.MAP_SHARED, mmap.PROT_READ) as view:
                    before = batches()
                    view.madvise(mmap.MADV_WILLNEED)
                    result[name] = batches() - before
                    assert view[:] == expected
            else:
                before = batches()
                if name == "readahead":
                    assert ctypes.CDLL(None).readahead(fd, 0, SIZE) == 0
                else:
                    os.posix_fadvise(fd, 0, SIZE, os.POSIX_FADV_WILLNEED)
                result[name] = batches() - before
                assert os.pread(fd, SIZE + 1, 0) == expected
    os.close(ctrl)

    # A fresh unsealed file cannot have a valid ancestor or cached body.
    # No explicit WILLNEED on this file. Let normal reads trigger lookahead.
    body = data("scan", 8 * SIZE)
    result["file"] = create("scan", body)
    expected = hashlib.sha256(body).digest()
    digest = hashlib.sha256()
    with open(ROOT + "scan", "rb", buffering=0) as f:
        reads = io()
        start = time.monotonic_ns()
        while chunk := f.read(65536):
            digest.update(chunk)
        result["scan_ns"] = time.monotonic_ns() - start
        result["reads"] = io() - reads
    assert digest.digest() == expected
    return result
