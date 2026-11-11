#!/usr/bin/env python3
"""A9 guest assertions. Failures propagate to the host through the serial log."""
import ctypes as C
import errno
import fcntl
import json
import mmap
import os
from pathlib import Path
import struct
import subprocess
import time

PAGE = 4096
LIBC = C.CDLL(None, use_errno=True)
LIBC.mmap.restype = C.c_void_p
LIBC.mmap.argtypes = [C.c_void_p, C.c_size_t, C.c_int, C.c_int, C.c_int, C.c_long]
LIBC.munmap.argtypes = [C.c_void_p, C.c_size_t]


class Extent(C.Structure):
    _fields_ = [(name, C.c_uint64) for name in ("logical", "offset", "length", "binding", "generation")]


class Create(C.Structure):
    _fields_ = [("length", C.c_uint64), ("generation", C.c_uint64),
                ("extents", C.c_uint64), ("count", C.c_uint32), ("id", C.c_uint32)]


class Inspect(C.Structure):
    _fields_ = [("id", C.c_uint32), ("fd", C.c_int32)] + [
        (name, C.c_uint64) for name in ("logical", "pfn", "shares", "dax_entries",
                                      "data_folios", "dax_calls", "bio_bytes", "capacity",
                                      "page_metadata_bytes")]


def ioctl(control, number, obj, output=True):
    command = ((3 if output else 1) << 30) | (C.sizeof(obj) << 16) | (ord("I") << 8) | number
    data = bytearray(C.string_at(C.addressof(obj), C.sizeof(obj)))
    fcntl.ioctl(control, command, data)
    C.memmove(C.addressof(obj), bytes(data), len(data))
    return obj


def create(control, table):
    if table.get('range_version', 1) not in (1, 2):
        raise ValueError('unknown runtime range version')
    if table.get('range_version') == 2:
        entries = (Extent * len(table['extents']))()
        for i, row in enumerate(table['extents']):
            if table.get('compact_extents'):
                if len(row) not in (5, 6) or (len(row) == 6 and row[5] not in (0, 1)):
                    raise ValueError('invalid range record')
                values, repeat = row[:5], len(row) == 6 and row[5]
            else:
                values = [row[name] for name, _ in Extent._fields_]
                repeat = row.get('repeat', False)
            if not 0 <= values[1] < (1 << 63):
                raise ValueError('range offset uses a reserved bit')
            for (name, _), value in zip(Extent._fields_, values):
                setattr(entries[i], name, value)
            if repeat:
                entries[i].offset |= 1 << 63
        arg = Create(table['length'], table['generation'], C.addressof(entries), len(entries), 0)
        return ioctl(control, 39, arg).id
    entries = (Extent * len(table["extents"]))(*[Extent(**e) for e in table["extents"]])
    arg = Create(table["length"], table["generation"], C.addressof(entries), len(entries), 0)
    return ioctl(control, 1, arg).id


def destroy(control, view):
    ioctl(control, 2, C.c_uint32(view), False)


def snapshot(control, view, fd, logical):
    arg = ioctl(control, 3, Inspect(id=view, fd=fd, logical=logical))
    return {name: getattr(arg, name) for name, _ in Inspect._fields_}


class Mapping:
    def __init__(self, fd, length, private=False, offset=0):
        self.length = length
        self.address = LIBC.mmap(None, length, mmap.PROT_READ | (mmap.PROT_WRITE if private else 0),
                                 mmap.MAP_PRIVATE if private else mmap.MAP_SHARED, fd, offset)
        if self.address == C.c_void_p(-1).value:
            raise OSError(C.get_errno(), "mmap")

    def read(self):
        return C.string_at(self.address, self.length)

    def pfn(self, page=0):
        with open("/proc/self/pagemap", "rb", buffering=0) as f:
            f.seek((self.address // PAGE + page) * 8)
            entry = struct.unpack("Q", f.read(8))[0]
        assert entry >> 63 == 1
        return entry & ((1 << 55) - 1)

    def close(self):
        assert LIBC.munmap(self.address, self.length) == 0


def expect_error(action, expected):
    try:
        action()
    except OSError as exc:
        assert exc.errno in expected, (exc, expected)
    else:
        raise AssertionError("operation unexpectedly succeeded")


def wait_file(path):
    start = time.monotonic()
    while not path.exists():
        if time.monotonic() - start > 120:
            raise TimeoutError(path)
        time.sleep(0.1)
    return json.loads(path.read_text())


def run(*args):
    subprocess.run(args, check=True)


def mount(view, name):
    path = Path("/run") / name
    path.mkdir(exist_ok=True)
    run("mount", "-t", "ext4", "-o", "ro,noload,dax=always", f"/dev/idax{view}", str(path))
    return path


def verify_tree(path):
    assert (path / "dir").stat().st_mode & 0o777 == 0o750
    assert (path / "dir/payload").stat().st_mode & 0o777 == 0o640
    a, b = (path / "dir/payload").stat(), (path / "hardlink").stat()
    assert a.st_ino == b.st_ino and a.st_nlink == 2
    assert os.readlink(path / "link") == "dir/payload"
    assert (path / "sparse").read_bytes() == b"S" * PAGE + b"\0" * (14 * PAGE) + b"E" * PAGE
    assert (path / "sparse").stat().st_blocks * 512 < 16 * PAGE


def main():
    parameters = dict(arg.split("=", 1) for arg in Path("/proc/cmdline").read_text().split() if "=" in arg)
    work = Path("/host") / parameters["idax.run"]
    fixture = json.loads((work / "fixture.json").read_text())
    table = wait_file(work / "table1.json")
    control = os.open("/dev/idax-control", os.O_RDWR)
    peer = parameters.get("idax.peer") == "1"
    expected = (b"A" * PAGE + b"C" * PAGE + b"B" * PAGE +
                b"B" * 512 + b"T" * 512 + b"B" * 3072 + b"Z" * PAGE +
                b"T" * 512 + b"\0" * 3584 + b"B" * (2 * PAGE))

    trace = Path("/trace")
    (trace / "current_tracer").write_text("function")
    (trace / "set_ftrace_filter").write_text("dax_iomap_rw\ndax_iomap_fault\n")
    (trace / "tracing_on").write_text("1")
    first = create(control, table)
    a = mount(first, "a")
    verify_tree(a)
    fa = os.open(a / "dir/payload", os.O_RDONLY)
    assert os.pread(fa, 8 * PAGE, 0) == expected
    ma = Mapping(fa, 8 * PAGE)
    assert ma.read() == expected
    disk = os.open(f"/dev/idax{first}", os.O_RDONLY)
    assert os.pread(disk, PAGE, table["length"] - PAGE) == b"\0" * PAGE
    os.close(disk)
    if peer:
        print("A9_PEER_READY", flush=True)
        wait_file(work / "peer-check.json")
        assert ma.read() == expected
        assert os.pread(fa, len(expected), 0) == expected
        print("A9_PEER_SURVIVED_UNBIND", flush=True)
        wait_file(work / "peer-release.json")
        ma.close()
        os.close(fa)
        run("umount", str(a))
        destroy(control, first)
        return

    second = create(control, table)
    b = mount(second, "b")
    verify_tree(b)
    fb = os.open(b / "dir/payload", os.O_RDONLY)
    assert os.fstat(fa).st_dev != os.fstat(fb).st_dev
    assert os.pread(fb, 8 * PAGE, 0) == expected
    mb = Mapping(fb, 8 * PAGE)
    assert mb.read() == expected
    for page in range(8):
        assert ma.pfn(page) == mb.pfn(page) != 0
    for view, fd, mapping in [(first, fa, ma), (second, fb, mb)]:
        for page in (0, 1, 2):
            s = snapshot(control, view, fd, fixture["blocks"][page] * PAGE)
            assert s["pfn"] == mapping.pfn(page) and s["shares"] == 2, s
            assert s["data_folios"] == 0 and s["dax_entries"] >= 8, s
            print("A9_SHARED", json.dumps(s), flush=True)
    expect_error(lambda: destroy(control, first), {errno.EBUSY})
    bad = json.loads(json.dumps(table))
    bad["extents"][0]["generation"] += 100
    expect_error(lambda: create(control, bad), {errno.ESTALE})
    bad = json.loads(json.dumps(table))
    bad["extents"][0]["offset"] += s["capacity"]
    expect_error(lambda: create(control, bad), {errno.ERANGE})
    bad = json.loads(json.dumps(table))
    bad["extents"][0]["logical"] = PAGE
    expect_error(lambda: create(control, bad), {errno.EINVAL})
    expect_error(lambda: os.open(a / "dir/payload", os.O_WRONLY), {errno.EROFS})
    expect_error(lambda: os.open(f"/dev/idax{first}", os.O_RDWR), {errno.EROFS, errno.EACCES})
    expect_error(lambda: mmap.mmap(fa, PAGE, flags=mmap.MAP_SHARED,
                                  prot=mmap.PROT_READ | mmap.PROT_WRITE), {errno.EACCES})
    private = Mapping(fa, PAGE, private=True)
    C.memset(private.address, ord("P"), PAGE)
    assert private.read() == b"P" * PAGE and private.pfn() != ma.pfn()
    assert ma.read() == expected and mb.read() == expected
    private.close()

    # Root guest deliberately bypasses filesystem permissions through /dev/mem.
    # EPT's read-only slot drops writes; data and zero placeholders stay intact.
    pfn = ma.pfn()
    # Match the driver's WB mapping; O_SYNC requests UC and PAT rejects that
    # alias before the read-only KVM slot can be tested.
    mem = os.open("/dev/mem", os.O_RDWR)
    raw = mmap.mmap(mem, PAGE, flags=mmap.MAP_SHARED,
                    prot=mmap.PROT_READ | mmap.PROT_WRITE, offset=pfn * PAGE)
    before = raw[:]
    raw[0] = ord("Z")
    assert raw[:] == before and ma.read() == expected
    raw.close()
    pci = next(p for p in Path("/sys/bus/pci/devices").iterdir()
               if (p / "vendor").read_text().strip() == "0x1b36" and
               (p / "device").read_text().strip() == "0x0015")
    resource = (pci / "resource").read_text().splitlines()[2].split()
    aperture, aperture_end = (int(value, 16) for value in resource[:2])
    hole = mmap.mmap(mem, PAGE, flags=mmap.MAP_SHARED,
                     prot=mmap.PROT_READ | mmap.PROT_WRITE, offset=aperture_end + 1 - PAGE)
    assert hole[:] == b"\0" * PAGE
    hole[0] = ord("Z")
    assert hole[:] == b"\0" * PAGE
    hole.close()
    os.close(mem)
    print("A9_PROTECTION_PASS", flush=True)

    print("A9_LIVE_READY", flush=True)
    table2 = wait_file(work / "table2.json")
    assert ma.read() == expected and mb.read() == expected
    third = create(control, table2)
    c = mount(third, "c")
    fc = os.open(c / "dir/payload", os.O_RDONLY)
    mc = Mapping(fc, 8 * PAGE)
    changed = expected[:2 * PAGE] + b"D" * PAGE + expected[3 * PAGE:]
    assert os.pread(fc, 8 * PAGE, 0) == changed and mc.read() == changed
    assert mc.pfn(0) == ma.pfn(0) and mc.pfn(1) == ma.pfn(1)
    assert mc.pfn(2) != ma.pfn(2)
    # Unmapping and unmounting one independent inode must leave the others live.
    ma.close()
    os.close(fa)
    run("umount", str(a))
    destroy(control, first)
    assert mb.read() == expected and mc.read() == changed
    os.close(fb)  # a VMA continues to own its file and mount
    expect_error(lambda: destroy(control, second), {errno.EBUSY})
    assert mb.read() == expected

    # Concurrent faults into independent inodes, including nonzero page indexes.
    children = []
    for path in (b, c) * 2:
        pid = os.fork()
        if pid == 0:
            try:
                fd = os.open(path / "dir/payload", os.O_RDONLY)
                for _ in range(100):
                    m = Mapping(fd, 8 * PAGE)
                    assert m.read() in (expected, changed)
                    m.close()
                os.close(fd)
            except BaseException:
                os._exit(1)
            os._exit(0)
        children.append(pid)
    for pid in children:
        assert os.waitpid(pid, 0)[1] == 0
    mb.close()
    run("umount", str(b))
    destroy(control, second)
    assert mc.read() == changed
    s = snapshot(control, third, fc, fixture["blocks"][0] * PAGE)
    assert s["shares"] == 1 and s["data_folios"] == 0, s
    print("A9_SURVIVING", json.dumps(s), flush=True)
    mc.close()
    os.close(fc)
    run("umount", str(c))
    destroy(control, third)

    # Repeat complete attach/fault/detach, so stale folio ownership is observable.
    for iteration in range(8):
        view = create(control, table2)
        path = mount(view, "repeat")
        fd = os.open(path / "dir/payload", os.O_RDONLY)
        m = Mapping(fd, 8 * PAGE)
        assert m.read() == changed
        for page in range(8):
            s = snapshot(control, view, fd, fixture["blocks"][page] * PAGE)
            assert s["shares"] == 1 and s["data_folios"] == 0, s
        m.close()
        os.close(fd)
        run("umount", str(path))
        destroy(control, view)
    print("A9_DRAINED", flush=True)
    wait_file(work / "unbind-done.json")
    expect_error(lambda: create(control, table), {errno.ESTALE})
    (trace / "tracing_on").write_text("0")
    text = (trace / "trace").read_text()
    read_count, fault_count = text.count("dax_iomap_rw"), text.count("dax_iomap_fault")
    assert read_count > 0 and fault_count > 0, text
    print(f"A9_DAX_TRACE read_calls={read_count} fault_calls={fault_count}", flush=True)
    print(f"A9_IO_BYTES payload_read={3 * len(expected)} private_file_pages=0 seal_body_copy=0", flush=True)
    log = subprocess.check_output(["dmesg"], text=True)
    for token in ("WARNING:", "BUG:", "KASAN:", "KCSAN:", "kernel BUG", "possible circular", "Oops:"):
        assert token not in log, log
    os.close(control)


if __name__ == "__main__":
    main()
