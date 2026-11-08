"""Byte-level checks across mapped write batches and extent boundaries."""
import ctypes as C
import errno
import fcntl
import mmap
import os
import struct
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import threading
import re
import subprocess

PAGE = 4096

class RangeWrites:
    def __init__(self, root, shared, private):
        self.shared = shared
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
        self.preparation = control, view, binding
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

    def cancel_range(self, offset, length):
        if not hasattr(self, 'preparation'):
            return
        control, view, binding = self.preparation
        request = bytearray(32+56*64)
        struct.pack_into('=QQIIII', request, 0, offset, length, 0, 0, 64, 0)
        fcntl.ioctl(self.fd, 0xc020660b, request, True)
        for i in range(struct.unpack_from('=I', request, 20)[0]):
            logical, physical, size = struct.unpack_from('=QQQ', request, 32+56*i)
            first, last = max(offset, logical), min(offset+length, logical+size)
            if first >= last:
                continue
            data = bytearray(struct.pack('=II6Q', view, 0, binding['index'],
                binding['generation'], physical+first-logical, last-first, 0, 0))
            fcntl.ioctl(control, (3<<30)|(56<<16)|(ord('I')<<8)|33, data, True)

    def pin_layout(self):
        class Iovec(C.Structure):
            _fields_ = [('base', C.c_void_p), ('length', C.c_size_t)]
        self.libc.vmsplice.argtypes = (C.c_int, C.POINTER(Iovec), C.c_ulong, C.c_uint)
        self.libc.vmsplice.restype = C.c_ssize_t
        pipe = os.pipe()
        try:
            iov = Iovec(self.a.address, PAGE)
            assert self.libc.vmsplice(pipe[1], C.byref(iov), 1, 0) == PAGE
            assert self.libc.fallocate(self.fd, 3, 0, PAGE) == 0
            assert self.a.read()[:PAGE] == self.b.read()[:PAGE] == bytes(PAGE)
            assert os.read(pipe[0], PAGE) == self.expected[:PAGE]
        finally:
            os.close(pipe[0]); os.close(pipe[1])
        assert os.pwrite(self.fd, self.expected[:PAGE], 0) == PAGE
        self.verify()

    def concurrent_transition(self):
        offset = 416*PAGE
        barrier = threading.Barrier(3)
        def syscall_writer():
            barrier.wait()
            for i in range(32):
                assert os.pwrite(self.fd,bytes([i])*32,offset+32)==32
        def mapped_writer():
            barrier.wait()
            for i in range(32):
                C.memmove(self.a.address+offset+128,bytes([i+64])*32,32)
        def permissions():
            barrier.wait()
            for _ in range(32):
                assert self.libc.mprotect(self.b.address,self.size,3)==0
                assert self.libc.mprotect(self.b.address,self.size,1)==0
        with ThreadPoolExecutor(max_workers=3) as workers:
            futures=[workers.submit(f) for f in (syscall_writer,mapped_writer,permissions)]
            for future in futures:future.result(timeout=30)
        self.expected[offset+32:offset+64]=bytes([31])*32
        self.expected[offset+128:offset+160]=bytes([95])*32
        self.verify()

    def huge_fallback(self):
        self.libc.madvise.argtypes=(C.c_void_p,C.c_size_t,C.c_int)
        enabled=Path('/sys/kernel/mm/transparent_hugepage').exists()
        trace=Path('/sys/kernel/debug/tracing')
        def probe_command(command):
            descriptor=os.open(trace/'kprobe_events',os.O_WRONLY)
            try:os.write(descriptor,command.encode())
            finally:os.close(descriptor)
        if enabled:
            if not trace.exists():
                subprocess.run(['mount','-t','debugfs','debugfs','/sys/kernel/debug'],check=True)
            probe_command('p:p20/huge ext4_dax_huge_fault order=$arg2:u32\n')
            (trace/'events/p20/huge/filter').write_text(f'order == 9 && common_pid == {os.getpid()}')
            (trace/'trace').write_text('')
            (trace/'events/p20/huge/enable').write_text('1')
        fresh=self.shared(self.fd,self.size)
        try:
            if enabled:
                assert self.libc.madvise(fresh.address,self.size,14)==0
                assert fresh.address%self.size==0
            assert fresh.read()==self.expected
            blocks=re.split(r'(?=^[0-9a-f]+-[0-9a-f]+ )',Path('/proc/self/smaps').read_text(),flags=re.M)
            block=next(b for b in blocks if b.startswith(f'{fresh.address:x}-'))
            field=re.search(r'^FilePmdMapped:\s+(\d+) kB$',block,re.M)
            assert field is None and not enabled or field and int(field[1])==0,block
            attempts=[]
            if enabled:
                (trace/'events/p20/huge/enable').write_text('0')
                attempts=[line for line in (trace/'trace').read_text().splitlines() if 'order=9' in line]
                assert attempts, 'aligned file mapping did not exercise the PMD fault fallback'
            return dict(bytes=self.size,address_aligned=fresh.address%self.size==0,
                        thp_enabled=enabled,file_pmd_kib=0,pmd_attempts=attempts)
        finally:
            fresh.close()
            if enabled:
                (trace/'events/p20/huge/enable').write_text('0')
                probe_command('-:p20/huge\n')

    def run(self):
        for n, (offset, length) in enumerate(((0, PAGE), (24*PAGE, 65536),
                    (64*PAGE, 262144), (192*PAGE+37, 262144+81))):
            value = bytes([73+n])*length
            assert os.pwrite(self.fd, value, offset) == length
            self.expected[offset:offset+length] = value
            self.verify()
        self.pin_layout()
        self.concurrent_transition()
        huge=self.huge_fallback()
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
        track_failure = Path('/sys/module/handoff/parameters/track_fail_after')
        if track_failure.exists():
            track_failure.write_text('0')
            try:
                assert os.pwrite(self.fd,b'R'*PAGE,440*PAGE)==PAGE
                self.expected[440*PAGE:441*PAGE]=b'R'*PAGE
                self.verify()
            finally:
                track_failure.write_text('-1')
        failure = Path('/sys/module/pool/parameters/pool_fail_pid')
        if failure.exists():
            self.cancel_range(448*PAGE, 16*PAGE)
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
                    mprotect_preserved=True, private_copy=True, aliases=2, pinned_hole=True,
                    concurrent_pwrite_mmap=64,concurrent_mprotect=64,huge_fallback=huge,
                    prepared_registration_failure=track_failure.exists())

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
