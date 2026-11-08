"""Byte-level checks across mapped write batches and extent boundaries."""
import ctypes as C
import errno
import fcntl
import mmap
import os
import struct
from pathlib import Path

PAGE = 4096

class RangeWrites:
    def __init__(self, root, shared, private):
        self.fd = os.open(root/'write-ranges', os.O_CREAT | os.O_RDWR, 0o600)
        self.size = 2 << 20
        self.expected = bytearray(bytes(range(256)) * (self.size//256))
        assert os.pwrite(self.fd, self.expected, 0) == self.size
        # Split the extent tree while retaining initialized file contents.
        libc = C.CDLL(None, use_errno=True)
        libc.fallocate.argtypes = (C.c_int, C.c_int, C.c_longlong, C.c_longlong)
        assert libc.fallocate(self.fd, 3, 32*PAGE, PAGE) == 0
        assert os.pwrite(self.fd, self.expected[32*PAGE:33*PAGE], 32*PAGE) == PAGE
        os.fsync(self.fd)
        self.a, self.b = shared(self.fd, self.size), shared(self.fd, self.size)
        self.private = private(self.fd, self.size, private=True)
        C.memmove(self.private.address+11, b'anon', 4)
        assert self.a.read() == self.b.read() == self.expected
        self.libc = libc
        libc.mprotect.argtypes = (C.c_void_p, C.c_size_t, C.c_int)
        libc.pwrite.argtypes = (C.c_int, C.c_void_p, C.c_size_t, C.c_longlong)
        libc.pwrite.restype = C.c_ssize_t
        assert libc.mprotect(self.b.address, self.size, mmap.PROT_READ) == 0

    def verify(self):
        assert self.a.read() == self.b.read() == os.pread(self.fd, self.size, 0) == self.expected
        assert self.private.read()[11:15] == b'anon'
        record = next(line for line in Path('/proc/self/maps').read_text().splitlines()
                      if int(line.split('-')[0], 16) == self.b.address)
        assert record.split()[1] == 'r--s', record

    def prepare(self, control, view, binding):
        request = bytearray(32+56*64)
        struct.pack_into('=QQIIII', request, 0, 0, self.size, 0, 0, 64, 0)
        fcntl.ioctl(self.fd, 0xc020660b, request, True)
        count = struct.unpack_from('=I', request, 20)[0]
        pages = 0
        for i in range(count):
            _, physical, length = struct.unpack_from('=QQQ', request, 32+56*i)
            data = bytearray(struct.pack('=II6Q', view, 0, binding['index'],
                binding['generation'], physical, length, 0, 0))
            fcntl.ioctl(control, (3<<30)|(56<<16)|(ord('I')<<8)|32, data, True)
            pages += struct.unpack_from('=Q', data, 40)[0]
        self.verify()
        return dict(pages=pages, bytes=self.size, original_preserved=True)

    def run(self):
        for n, (offset, length) in enumerate(((0, PAGE), (24*PAGE, 65536),
                    (64*PAGE, 262144), (192*PAGE+37, 262144+81))):
            value = bytes([73+n])*length
            assert os.pwrite(self.fd, value, offset) == length
            self.expected[offset:offset+length] = value
            self.verify()
        offset, length = 320*PAGE+17, 65536
        value = self.a.read()[offset-17:offset-17+length]
        assert self.libc.pwrite(self.fd, self.a.address+offset-17, length, offset) == length
        self.expected[offset:offset+length] = value
        self.verify()
        source = mmap.mmap(-1, 17*PAGE)
        source[:] = b'F'*(17*PAGE)
        address = C.addressof(C.c_char.from_buffer(source))
        assert self.libc.mprotect(address+16*PAGE, PAGE, 0) == 0
        try:
            copied = self.libc.pwrite(self.fd, address, 17*PAGE, 384*PAGE)
            assert copied == 16*PAGE, (copied, C.get_errno())
            self.expected[384*PAGE:400*PAGE] = b'F'*(16*PAGE)
        finally:
            assert self.libc.mprotect(address+16*PAGE, PAGE, 3) == 0
            source.close()
        self.verify()
        # A whole-page first write whose source faults halfway must publish
        # only the readable prefix after leaving the no-fault copy path.
        source = mmap.mmap(-1, 2*PAGE)
        source[:] = b'S'*(2*PAGE)
        address = C.addressof(C.c_char.from_buffer(source))
        assert self.libc.mprotect(address+PAGE, PAGE, 0) == 0
        try:
            copied = self.libc.pwrite(self.fd, address+PAGE//2, PAGE, 432*PAGE)
            assert copied == PAGE//2, (copied, C.get_errno())
            self.expected[432*PAGE:432*PAGE+copied] = b'S'*copied
        finally:
            assert self.libc.mprotect(address+PAGE, PAGE, 3) == 0
            source.close()
        self.verify()
        failure = Path('/sys/module/pool/parameters/pool_fail_pid')
        if failure.exists():
            after = failure.with_name('pool_fail_after')
            after.write_text('5')
            failure.write_text(str(os.getpid()))
            try:
                written = os.pwrite(self.fd, b'G'*(16*PAGE), 448*PAGE)
                assert written == 5*PAGE, (written, failure.read_text(), after.read_text())
                self.expected[448*PAGE:453*PAGE] = b'G'*(5*PAGE)
            finally:
                failure.write_text('0'); after.write_text('0')
            self.verify()
        os.fsync(self.fd)
        return dict(bytes=self.size, sizes=[4096,65536,262144], unaligned=True,
                    cross_batch=True, split_extent=True, short_prefix=16*PAGE, first_short_prefix=PAGE//2,
                    mprotect_preserved=True, private_copy=True, aliases=2)

    def close(self):
        self.private.close(); self.a.close(); self.b.close(); os.close(self.fd)


def pressure_writes(root, capacity, control, view):
    fd = os.open(root/'write-pressure', os.O_CREAT | os.O_RDWR, 0o600)
    size = 3*capacity*PAGE
    value = bytes(range(256))*1024
    offset, calls, short = 0, 0, 0
    while offset < size:
        part = value[:min(len(value), size-offset)]
        written = os.pwrite(fd, part, offset)
        assert written > 0
        offset += written
        calls += 1
        short += written < len(part)
    os.fsync(fd)
    # Keep a VMA over the file while replacing successive windows. Reclaim
    # drops the PTEs from each completed window before the next one is dirty.
    mapped = mmap.mmap(fd, size, access=mmap.ACCESS_WRITE)
    for offset in range(0, size, len(value)):
        length = min(len(value), size-offset)
        assert mapped[offset:offset+length] == value[:length]
        done = 0
        while done < length:
            written = os.pwrite(fd, value[done:length], offset+done)
            assert written > 0
            done += written
        assert mapped[offset:offset+length] == value[:length]
        mapped.madvise(mmap.MADV_DONTNEED, offset, length)
    mapped.close(); os.fsync(fd)
    for offset in range(0, size, len(value)):
        assert os.pread(fd, min(len(value), size-offset), offset) == value[:min(len(value),size-offset)]
    os.close(fd)
    stats = bytearray(120)
    struct.pack_into('=I', stats, 0, view)
    fcntl.ioctl(control, (3 << 30) | (120 << 16) | (ord('I') << 8) | 16, stats, True)
    counters = struct.unpack_from('=14Q', stats, 8)
    assert counters[0] <= capacity and counters[6] > 0
    return dict(bytes=size, resident_limit_bytes=capacity*PAGE, calls=calls,
                short_writes=short, mapped_windows=True, verified=True,
                evictions=counters[6], reloads=counters[7], pressure_pages=counters[8])
