"""Deterministic ext4 fixture. Executed only inside a disposable guest."""
import ctypes
import fcntl
import hashlib
import json
import mmap
import os
import struct
import subprocess

PAGE = 4096
MIB = 1 << 20
ROOT = "/testbed/.idax-read-"
LIBC = ctypes.CDLL(None, use_errno=True)
CASES = ("pread", "preadv", "splice", "sendfile", "copy_file_range", "cp",
         "fadvise", "readahead", "madvise", "shared", "private", "populate")
FILES = {state + "-" + name: MIB for state in ("hot", "cold") for name in CASES}
FILES.update({"cold-large": 65 * MIB, "cold-hole": MIB, "hot-pipe": MIB})
CHANGE = 73 * PAGE + 19


def content(name):
    size = FILES[name]
    # Unique by file and logical page, including both sides of the 64 MiB limit.
    return b"".join(hashlib.sha256((name + str(i)).encode()).digest() * 128
                    for i in range(size // PAGE))


def prepare():
    files = {}
    for name, size in FILES.items():
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if name.startswith("cold-"):
            flags |= os.O_DIRECT
        fd = os.open(ROOT + name, flags, 0o600)
        try:
            with mmap.mmap(-1, size) as buf:
                buf[:] = content(name)
                start = PAGE if name == "cold-hole" else 0
                assert os.pwrite(fd, memoryview(buf)[start:], start) == size - start
            st = os.fstat(fd)
            assert st.st_dev == os.stat("/dev/vdb").st_rdev and st.st_size == size
            generation, = struct.unpack("I", fcntl.ioctl(fd, 0x80087601, bytes(8))[:4])
            files[name] = [st.st_ino, generation, size]
        finally:
            os.close(fd)
    return files


def splice(fd, pipe, size):
    count = LIBC.splice(fd, None, pipe, None, size, 0)
    if count < 0:
        raise OSError(ctypes.get_errno(), "splice")
    return count


def pipe_read(fd, size):
    r, w = os.pipe()
    try:
        # Misaligned start and a request past EOF. Keep the first byte too.
        result = os.read(fd, 1)
        while True:
            count = splice(fd, w, size)
            if not count:
                break
            chunk = os.read(r, count)
            assert len(chunk) == count
            result += chunk
        return result
    finally:
        os.close(w)
        os.close(r)


def copy_file(name, fd, method, data):
    dest = ROOT + name + ".out"
    if method == "cp":
        subprocess.run(["cp", "-a", ROOT + name, dest], check=True)
    else:
        out = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            pos = 0
            while pos < len(data):
                if method == "sendfile":
                    count = os.sendfile(out, fd, None, len(data) - pos)
                else:
                    count = LIBC.copy_file_range(fd, None, out, None, len(data) - pos, 0)
                if count <= 0:
                    raise OSError(ctypes.get_errno(), method)
                pos += count
        finally:
            os.close(out)
    with open(dest, "r+b", buffering=0) as output:
        assert output.read() == data
        assert os.pwrite(output.fileno(), b"edit", CHANGE) == 4
        assert os.pread(output.fileno(), 4, CHANGE) == b"edit"
        assert os.pread(fd, 4, CHANGE) == data[CHANGE:CHANGE+4] != b"edit"
        return os.fstat(output.fileno()).st_ino


def read_files():
    targets = {}
    for name, size in FILES.items():
        method = name.split("-")[1]
        data = content(name)
        fd = os.open(ROOT + name, os.O_RDWR)
        try:
            if method in ("cp", "copy_file_range", "sendfile"):
                targets[name] = copy_file(name, fd, method, data)
            elif method == "splice":
                assert pipe_read(fd, size) == data
            elif method == "pipe":
                # A single small pipe cannot accept a whole file.
                r, w = os.pipe()
                count = splice(fd, w, size)
                assert 0 < count < size and os.read(r, count) == data[:count]
                os.close(r)
                os.close(w)
                targets["first_bytes"] = count
            elif method in ("shared", "private", "populate", "madvise"):
                flags = mmap.MAP_PRIVATE if method == "private" else mmap.MAP_SHARED
                if method == "populate":
                    flags |= 0x8000  # MAP_POPULATE on the x86-64 guest
                with mmap.mmap(fd, size, flags, mmap.PROT_READ | mmap.PROT_WRITE) as m:
                    if method == "madvise":
                        m.madvise(mmap.MADV_WILLNEED)
                    assert m[:] == data, name
                    if method == "private":
                        m[CHANGE] ^= 1
                        assert os.pread(fd, 1, CHANGE) == data[CHANGE:CHANGE+1]
            elif method == "preadv":
                a, b = bytearray(37), bytearray(size - 37)
                assert os.preadv(fd, [a, b], 0) == size and a + b == data
            elif method == "hole":
                assert os.pread(fd, PAGE, 0) == bytes(PAGE)
                assert os.pread(fd, size - PAGE, PAGE) == data[PAGE:]
                assert os.pread(fd, PAGE + 2, PAGE - 1) == b"\0" + data[PAGE:2*PAGE+1]
            else:
                if method == "fadvise":
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_WILLNEED)
                elif method == "readahead":
                    assert LIBC.readahead(fd, 0, size) == 0
                else:
                    assert method in ("pread", "large")
                assert os.pread(fd, size, 0) == data, name
        finally:
            os.close(fd)
    return targets


def modify():
    for name in ("hot-splice", "cold-shared", "hot-pipe", "cold-hole"):
        with open(ROOT + name, "r+b", buffering=0) as f:
            fd = f.fileno()
            if name == "hot-pipe":
                r, w = os.pipe()
                count = splice(fd, w, PAGE)
                assert count == PAGE
                os.ftruncate(fd, PAGE)
                assert os.read(r, count) == content(name)[:count]
                assert os.pwrite(fd, b"edit", 0) == 4
                os.close(w)
                os.close(r)
            elif name == "cold-hole":
                assert os.pwrite(fd, b"edit", 17) == 4
            elif name == "cold-shared":
                with mmap.mmap(fd, 0) as view:
                    assert view[CHANGE:CHANGE+4] == content(name)[CHANGE:CHANGE+4]
                    view[CHANGE:CHANGE+4] = b"edit"
            else:
                assert os.pwrite(fd, b"edit", CHANGE) == 4
    return True


def verify(writer):
    for name in ("hot-splice", "cold-shared", "hot-pipe", "cold-hole"):
        data = content(name)
        if name == "cold-hole":
            data = bytes(PAGE) + data[PAGE:]
        if writer:
            if name == "cold-hole":
                data = data[:17] + b"edit" + data[21:]
            elif name == "hot-pipe":
                data = b"edit" + data[4:PAGE]
            else:
                data = data[:CHANGE] + b"edit" + data[CHANGE+4:]
        with open(ROOT + name, "rb", buffering=0) as f:
            assert f.read() == data, name
            if name == "hot-splice":
                f.seek(0)
                assert pipe_read(f.fileno(), len(data)) == data
    return True
