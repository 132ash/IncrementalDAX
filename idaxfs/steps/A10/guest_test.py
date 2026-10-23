#!/usr/bin/env python3
"""Small deterministic syscall and backing-storage acceptance for A10."""
import ctypes as C
import errno
import json
import mmap
import multiprocessing as mp
import os
from pathlib import Path
import random
import stat
import sys

sys.path.insert(0, "/host/steps/A9")
from guest_test import (PAGE, LIBC, Mapping, create, destroy, expect_error,
                        ioctl, run, snapshot, verify_tree, wait_file)

LIBC.fallocate.argtypes = [C.c_int, C.c_int, C.c_longlong, C.c_longlong]
LIBC.pwrite.argtypes = [C.c_int, C.c_void_p, C.c_size_t, C.c_longlong]
LIBC.pwrite.restype = C.c_ssize_t
EXPECTED = (b"A" * PAGE + b"C" * PAGE + b"B" * PAGE +
            b"B" * 512 + b"T" * 512 + b"B" * 3072 + b"Z" * PAGE +
            b"T" * 512 + b"\0" * 3584 + b"B" * (2 * PAGE))


class Attach(C.Structure):
    _fields_ = [("id", C.c_uint32), ("fd", C.c_int32)]


class Status(C.Structure):
    _fields_ = [("id", C.c_uint32), ("state", C.c_uint32)] + [
        (name, C.c_uint64) for name in ("logical", "upper_offset", "private_pages",
         "capacity_pages", "cow_bytes", "write_bytes", "read_bytes", "flushes")] + [
        ("error", C.c_int32), ("reserved", C.c_uint32)]


def attach(control, view, path):
    fd = os.open(path, os.O_RDWR)
    try:
        ioctl(control, 4, Attach(view, fd), False)
    finally:
        os.close(fd)


def status(control, view, logical=0):
    arg = ioctl(control, 5, Status(id=view, logical=logical))
    return {name: getattr(arg, name) for name, _ in Status._fields_}


def mount(device, name, readonly=False, reference=False):
    path = Path("/run") / name
    path.mkdir(exist_ok=True)
    options = "ro,noload,dax=always" if readonly else (
        "rw,dax=never" if reference else "rw,dax=always")
    run("mount", "-t", "ext4", "-o", options + ",noatime", str(device), str(path))
    return path


def punch(fd, offset, length):
    if LIBC.fallocate(fd, 3, offset, length):
        raise OSError(C.get_errno(), "fallocate punch")


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def tree(path):
    result = {}
    for p in sorted(path.rglob("*")):
        s = p.lstat()
        name = str(p.relative_to(path))
        data = p.read_bytes() if stat.S_ISREG(s.st_mode) else (
            os.readlink(p) if stat.S_ISLNK(s.st_mode) else None)
        result[name] = (s.st_mode, s.st_nlink, data)
    return result


def random_io(root):
    rng = random.Random(10)
    fd = os.open(root / "random", os.O_CREAT | os.O_RDWR, 0o600)
    model = bytearray()
    try:
        for step in range(64):
            kind = rng.randrange(3)
            off = rng.randrange(4 * PAGE)
            size = rng.randrange(1, PAGE + 97)
            if kind == 0:
                payload = bytes([step]) * size
                assert os.pwrite(fd, payload, off) == size
                model.extend(b"\0" * max(0, off + size - len(model)))
                model[off:off + size] = payload
            elif kind == 1:
                os.ftruncate(fd, off)
                if off < len(model):
                    del model[off:]
                else:
                    model.extend(b"\0" * (off - len(model)))
            else:
                punch(fd, off, size)
                end = min(off + size, len(model))
                if off < end:
                    model[off:end] = b"\0" * (end - off)
            assert os.pread(fd, len(model) + PAGE, 0) == model, (root, step, kind)
        os.fsync(fd)
    finally:
        os.close(fd)


def operations(root):
    fd = os.open(root / "dir/payload", os.O_RDWR)
    original = os.fstat(fd)
    assert os.pwrite(fd, b"p" * 31, PAGE + 37) == 31
    assert os.pwrite(fd, b"x" * (PAGE + 117), 2 * PAGE - 19) == PAGE + 117
    append = os.open(root / "hardlink", os.O_WRONLY | os.O_APPEND)
    assert os.write(append, b"appended") == 8
    os.close(append)
    assert os.pread(fd, 8, len(EXPECTED)) == b"appended"
    os.ftruncate(fd, 5 * PAGE + 73)
    os.ftruncate(fd, 8 * PAGE + 123)
    assert os.pread(fd, 3 * PAGE + 50, 5 * PAGE + 73) == b"\0" * (3 * PAGE + 50)
    punch(fd, PAGE + 31, 2 * PAGE + 93)
    assert os.pread(fd, 2 * PAGE + 93, PAGE + 31) == b"\0" * (2 * PAGE + 93)
    punch(fd, 4 * PAGE, PAGE)
    os.rename(root / "dir", root / "moved")
    assert os.fstat(fd).st_ino == original.st_ino
    assert (root / "hardlink").read_bytes() == os.pread(fd, 20 * PAGE, 0)
    os.unlink(root / "moved/payload")
    os.unlink(root / "hardlink")
    assert os.fstat(fd).st_nlink == 0
    assert os.pwrite(fd, b"still open", 7) == 10
    assert os.pread(fd, 10, 7) == b"still open"
    os.fsync(fd)
    os.close(fd)

    (root / "newdir").mkdir(mode=0o750)
    path = root / "newdir/file"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o640)
    assert os.pwrite(fd, b"sparse tail", 3 * PAGE + 19) == 11
    assert os.pread(fd, 3 * PAGE + 19, 0) == b"\0" * (3 * PAGE + 19)
    os.link(path, root / "newdir/link")
    os.chmod(path, 0o600)
    os.setxattr(path, "user.a10", b"metadata")
    os.fsync(fd)
    os.close(fd)
    (root / "replacement").write_bytes(b"old destination")
    old = os.open(root / "replacement", os.O_RDONLY)
    os.rename(path, root / "replacement")
    assert os.read(old, 100) == b"old destination"
    os.close(old)
    assert (root / "replacement").stat().st_ino == (root / "newdir/link").stat().st_ino
    assert os.getxattr(root / "replacement", "user.a10") == b"metadata"
    fsync_dir(root / "newdir")
    fsync_dir(root)
    random_io(root)


def concurrent_writer(root, byte, ready, start):
    try:
        ready.send(True)
        start.recv()
        fd = os.open(root / "dir/payload", os.O_RDWR)
        for n in range(24):
            assert os.pwrite(fd, byte * 71, 3 * PAGE + 17) == 71
            assert os.pread(fd, 71, 3 * PAGE + 17) == byte * 71
        (root / f"only-{byte.decode()}").mkdir()
        os.fsync(fd)
        os.close(fd)
    except Exception:
        import traceback
        traceback.print_exc()
        raise


def direct_io(path, offset, payload=None):
    fd = os.open(path, (os.O_RDWR if payload is not None else os.O_RDONLY) | os.O_DIRECT)
    buf = mmap.mmap(-1, PAGE)
    try:
        if payload is None:
            assert os.preadv(fd, [buf], offset) == PAGE
            return buf[:]
        buf[:] = payload
        assert os.pwrite(fd, buf, offset) == PAGE
    finally:
        buf.close()
        os.close(fd)


def usercopy_tests(control, view, fd, blocks):
    before = os.pread(fd, len(EXPECTED), 0)
    for page in (1, 6):  # canonical private page, then an untouched shared page
        assert LIBC.pwrite(fd, C.c_void_p(1), PAGE, page * PAGE) == -1
        assert C.get_errno() == errno.EFAULT
        assert os.pread(fd, len(before), 0) == before
    assert status(control, view, blocks[6] * PAGE)["state"] == 0
    size = os.fstat(fd).st_size
    assert LIBC.pwrite(fd, C.c_void_p(1), PAGE, size + PAGE) == -1
    assert C.get_errno() == errno.EFAULT and os.fstat(fd).st_size == size

    class Iovec(C.Structure):
        _fields_ = [("base", C.c_void_p), ("length", C.c_size_t)]
    LIBC.pwritev.argtypes = [C.c_int, C.POINTER(Iovec), C.c_int, C.c_longlong]
    LIBC.pwritev.restype = C.c_ssize_t
    good = C.create_string_buffer(b"v" * 127)
    vec = (Iovec * 2)(Iovec(C.addressof(good), 127), Iovec(1, PAGE - 127))
    assert LIBC.pwritev(fd, vec, 2, 6 * PAGE) == 127
    assert os.pread(fd, PAGE, 6 * PAGE) == b"v" * 127 + b"B" * (PAGE - 127)
    old = status(control, view)
    assert os.pwrite(fd, b"F" * PAGE, 7 * PAGE) == PAGE
    assert status(control, view)["cow_bytes"] == old["cow_bytes"]
    assert os.pread(fd, PAGE, 7 * PAGE) == b"F" * PAGE


def negative_tests(control, table):
    small = create(control, table)
    attach(control, small, "/dev/vde")
    expect_error(lambda: attach(control, small, "/dev/vde"), {errno.EBUSY})
    other = create(control, table)
    expect_error(lambda: attach(control, other, "/dev/vde"), {errno.EBUSY})
    bad = os.open("/dev/vdf", os.O_RDONLY)
    expect_error(lambda: ioctl(control, 4, Attach(other, bad), False), {errno.EINVAL})
    os.close(bad)
    expect_error(lambda: attach(control, other, f"/dev/idax{small}"), {errno.EINVAL})
    expect_error(lambda: status(control, small, 1), {errno.ERANGE})
    direct_io(f"/dev/idax{small}", 0, b"Q" * PAGE)
    expect_error(lambda: direct_io(f"/dev/idax{small}", PAGE, b"R" * PAGE), {errno.ENOSPC})
    assert direct_io(f"/dev/idax{small}", 0) == b"Q" * PAGE
    s = status(control, small)
    assert s["private_pages"] == s["capacity_pages"] == 1 and s["cow_bytes"] == 0
    assert status(control, small, PAGE)["state"] == 0
    destroy(control, small)
    destroy(control, other)

    run("dmsetup", "create", "a10-error", "--table", "0 128 linear /dev/vdf 0")
    run("dmsetup", "mknodes", "a10-error")
    broken = create(control, table)
    attach(control, broken, "/dev/mapper/a10-error")
    direct_io(f"/dev/idax{broken}", 0, b"S" * PAGE)
    run("dmsetup", "suspend", "a10-error")
    run("dmsetup", "reload", "a10-error", "--table", "0 128 error")
    run("dmsetup", "resume", "a10-error")
    expect_error(lambda: direct_io(f"/dev/idax{broken}", 0, b"T" * PAGE), {errno.EIO})
    expect_error(lambda: direct_io(f"/dev/idax{broken}", 0), {errno.EIO})
    assert status(control, broken)["error"] == -errno.EIO
    destroy(control, broken)
    run("dmsetup", "remove", "a10-error")
    return s


def main():
    parameters = dict(arg.split("=", 1) for arg in Path("/proc/cmdline").read_text().split() if "=" in arg)
    work = Path("/host") / parameters["idax.run"]
    fixture = json.loads((work / "fixture.json").read_text())
    table = wait_file(work / "table1.json")
    control = os.open("/dev/idax-control", os.O_RDWR)
    trace = Path("/trace")
    (trace / "current_tracer").write_text("function")
    (trace / "set_ftrace_filter").write_text("dax_iomap_rw\nidax_private_rw\nidax_submit_bio\n")
    (trace / "tracing_on").write_text("1")
    a, b, ro = [create(control, table) for _ in range(3)]
    attach(control, a, "/dev/vdb")
    attach(control, b, "/dev/vdc")
    pa, pb = mount(f"/dev/idax{a}", "a"), mount(f"/dev/idax{b}", "b")
    pr = mount("/dev/vdd", "ref", reference=True)
    original = mount(f"/dev/idax{ro}", "original", readonly=True)
    for path in (pa, pb, pr, original):
        verify_tree(path)
        assert (path / "dir/payload").read_bytes() == EXPECTED
    fa = os.open(pa / "dir/payload", os.O_RDWR)
    fb = os.open(pb / "dir/payload", os.O_RDONLY)
    fr = os.open(original / "dir/payload", os.O_RDONLY)
    mapped = Mapping(fr, len(EXPECTED))
    assert mapped.read() == EXPECTED
    assert os.fstat(fa).st_dev != os.fstat(fb).st_dev
    ino = os.fstat(fa).st_ino
    expect_error(lambda: Mapping(fa, PAGE), {errno.EOPNOTSUPP})
    expect_error(lambda: Mapping(fa, PAGE, private=True), {errno.EOPNOTSUPP})
    expect_error(lambda: attach(control, a, "/dev/vdf"), {errno.EBUSY})
    before = status(control, a)
    assert os.pwrite(fa, b"p" * 31, PAGE + 37) == 31
    os.fsync(fa)
    expected = bytearray(EXPECTED)
    expected[PAGE + 37:PAGE + 68] = b"p" * 31
    assert os.pread(fa, len(expected), 0) == expected
    assert (pa / "hardlink").read_bytes() == expected
    assert os.pread(fb, len(EXPECTED), 0) == EXPECTED
    assert mapped.read() == EXPECTED and os.fstat(fa).st_ino == ino
    pages = [status(control, a, block * PAGE) for block in fixture["blocks"]]
    assert [p["state"] for p in pages] == [0, 1, 0, 0, 0, 0, 0, 0]
    assert pages[1]["cow_bytes"] - before["cow_bytes"] == PAGE
    assert snapshot(control, a, fa, fixture["blocks"][1] * PAGE)["pfn"] == 0
    for view, fd in ((a, fa), (b, fb)):
        observed = snapshot(control, view, fd, fixture["blocks"][0] * PAGE)
        assert observed["data_folios"] == observed["dax_entries"] == 0, observed
        assert observed["dax_calls"] > 0
    print("A10_FIRST_WRITE", json.dumps(pages[1]), flush=True)
    wait_file(work / "host-checked.json")
    usercopy_tests(control, a, fa, fixture["blocks"])

    # Same path and shared ancestor, independent data and directory updates.
    children = []
    for root, byte in ((pa, b"a"), (pb, b"b")):
        recv, send = mp.Pipe(False)
        start_recv, start_send = mp.Pipe(False)
        child = mp.Process(target=concurrent_writer, args=(root, byte, send, start_recv))
        child.start()
        assert recv.recv()
        children.append((child, start_send))
    for child, start in children:
        start.send(True)
    for child, _ in children:
        child.join(30)
        assert child.exitcode == 0
    assert not (pa / "only-b").exists() and not (pb / "only-a").exists()
    assert os.pread(fa, 71, 3 * PAGE + 17) == b"a" * 71
    assert os.pread(fb, 71, 3 * PAGE + 17) == b"b" * 71
    assert mapped.read() == EXPECTED
    # Restore the controlled inputs for the block-reference comparison.
    assert os.pwrite(fa, EXPECTED[3 * PAGE:4 * PAGE], 3 * PAGE) == PAGE
    os.rmdir(pa / "only-a")
    os.close(fa)
    os.close(fb)
    operations(pa)
    operations(pr)
    assert tree(pa) == tree(pr)
    assert (pb / "dir/payload").exists() and not (pb / "newdir").exists()
    expected_tree = tree(pa)
    os.sync()
    run("umount", str(pa))
    run("umount", str(pr))
    # Read ext4 metadata through the same layered block frontend after unmount.
    run("e2fsck", "-fn", f"/dev/idax{a}")
    pa = mount(f"/dev/idax{a}", "a")
    assert tree(pa) == expected_tree
    run("umount", str(pa))
    run("umount", str(pb))
    counts = []
    for view, upper in ((a, "/dev/vdb"), (b, "/dev/vdc")):
        private = [status(control, view, p * PAGE) for p in range(table["length"] // PAGE)]
        private = [s for s in private if s["state"]]
        assert len(private) == status(control, view)["private_pages"]
        for s in private:
            assert direct_io(f"/dev/idax{view}", s["logical"]) == direct_io(upper, s["upper_offset"])
        counts.append(status(control, view))
    assert mapped.read() == EXPECTED
    mapped.close()
    os.close(fr)
    run("umount", str(original))
    for view in (a, b, ro):
        destroy(control, view)
    small = negative_tests(control, table)
    (trace / "tracing_on").write_text("0")
    tracing = (trace / "trace").read_text()
    paths = {name: tracing.count(name + " <-") for name in (
        "dax_iomap_rw", "idax_private_rw", "idax_submit_bio")}
    assert all(paths.values()), paths
    print("A10_REPORT", json.dumps({"private_storage": counts, "capacity_test": small,
          "trace_calls": paths, "random_operations_per_filesystem": 64,
          "concurrent_writes_per_instance": 24, "block_reference_equal": True,
          "all_private_backing_pages_equal": True, "same_view_remount_equal": True}), flush=True)
    os.close(control)


if __name__ == "__main__":
    main()
