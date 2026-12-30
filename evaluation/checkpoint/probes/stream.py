"""Read only the owned diagnostic VM's ring and pagemap. No task payload access."""
from contextlib import ExitStack
from pathlib import Path
import json
import os
import struct

PAGE = 4096
GIB = 1 << 30
ROWS = 1 << 18
RECORD = struct.Struct('<QQIIII')
PRESENT = 1 << 63
MASK = (1 << 55)-1
MODULE = Path(__file__).resolve().parents[1] / '.artifacts/page-probe/probe.ko'

INSTALL = '''
import os, ctypes
libc = ctypes.CDLL(None, use_errno=True)
dev = os.stat('/dev/vdb').st_rdev
flags = ("major_id=%d minor_id=%d" % (os.major(dev), os.minor(dev))).encode()
with open("/opt/asb-input/probe.ko", "rb") as probe:
    if libc.syscall(313, probe.fileno(), flags, 0):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    # The kernel owns the loaded module. Do not expose the staging file
    # to tools enumerating the task inputs, or to any restored child.
    os.unlink(probe.name)
print(open("/proc/idax_observe").read())
'''


async def install(backend, sid, *, module=MODULE, rows=ROWS):
    await backend.command('upload', sid, module, '/opt/asb-input/probe.ko')
    value = await backend.command('exec', sid, '--', 'python3', '-IBS', '-c', INSTALL)
    if value.get('exit_code') or value.get('stdout_truncated'):
        raise ValueError('diagnostic module installation failed: ' + value.get('stderr', '')[-240:])
    missed, *gpfn = map(int, value['stdout'].split())
    if missed or len(set(gpfn)) != len(gpfn) or len(gpfn) != 1 + rows * RECORD.size // PAGE:
        raise ValueError('diagnostic ring registration failed')
    return gpfn


def offset(pfn):
    """Firecracker's 1 GiB x86 MMIO hole is absent from the RAM image."""
    addr = pfn * PAGE
    if 0 <= addr < 3 * GIB:
        return addr
    if 4 * GIB <= addr < 9 * GIB:
        return addr - GIB
    raise ValueError('guest PFN outside 8 GiB RAM')


def regions(vm, *, gib=8):
    # Unlike a /proc/maps heuristic this works after a RAM discard splits
    # a private file mapping into two file VMAs and one anonymous VMA.
    from host_sandbox_monitor import UnixHTTP
    connection = UnixHTTP(vm['api_socket'])
    try:
        connection.request('GET', '/vm/guest-memory-regions')
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError('Firecracker RAM layout unavailable')
        spans = json.loads(response.read(1 << 20))
    finally:
        connection.close()
    if (gib not in (4, 8) or [(s['offset'], s['size']) for s in spans] != [(0, 3*GIB), (3*GIB, (gib-3)*GIB)]
            or any(s['base_host_virt_addr'] % PAGE for s in spans)):
        raise ValueError(f'expected {gib} GiB Firecracker RAM, 1 GiB MMIO gap')
    return spans


def translate(spans, pfn):
    pos = offset(pfn)
    region = spans[int(pos >= 3*GIB)]
    return region['base_host_virt_addr'] + pos - region['offset']


def read_at(fd, pos, size):
    data = os.pread(fd, size, pos)
    if len(data) != size:
        raise ValueError('short diagnostic read')
    return data


def project(pm, spans, pfns):
    """Read one 512-entry metadata page per 2 MiB of queried host VA."""
    if not pfns:
        return {}
    values = {}
    cache = {}
    for p in pfns:
        address = translate(spans, p)
        chunk, index = divmod(address // PAGE, 512)
        if chunk not in cache:
            cache[chunk] = read_at(pm.fileno(), chunk * PAGE, PAGE)
        raw, = struct.unpack_from('<Q', cache[chunk], index * 8)
        if raw & PRESENT:
            if not raw & MASK:
                raise PermissionError('host PFNs masked')
            values[p] = raw
    return values


class Stream:
    def __init__(self, proc, pages, spans, cursor, output):
        self.pages, self.spans, self.cursor = pages, spans, cursor
        self.rows = (len(pages) - 1) * PAGE // RECORD.size
        self.addr = [translate(self.spans, p) for p in pages]
        with ExitStack() as opened:
            self.mem = opened.enter_context((proc / 'mem').open('rb', buffering=0))
            self.pm = opened.enter_context((proc / 'pagemap').open('rb', buffering=0))
            self.file = opened.enter_context(output.open('xb'))
            opened.pop_all()

    def head(self):
        magic, pos = struct.unpack('<8sQ', read_at(self.mem.fileno(), self.addr[0], 16))
        if magic != b'IDAXLOG1':
            raise ValueError('wrong guest ring mapping')
        return pos

    def drain(self):
        stop = self.head()
        if not self.cursor <= stop <= self.cursor + self.rows:
            raise ValueError('guest ring overflow or crossed parent cursor')
        if self.cursor == stop:
            return b''
        raw = bytearray()
        before = self.cursor
        while self.cursor < stop:
            page, inner = divmod(self.cursor % self.rows * RECORD.size, PAGE)
            length = min((stop-self.cursor) * RECORD.size, PAGE-inner)
            raw += read_at(self.mem.fileno(), self.addr[1+page]+inner, length)
            self.cursor += length // RECORD.size
        if self.head() > before + self.rows:
            raise ValueError('ring overwritten during collection')
        self.file.write(raw)
        return raw

    def pagemap(self, pfns):
        return project(self.pm, self.spans, pfns)

    def close(self):
        self.file.close()
        self.mem.close()
        self.pm.close()
