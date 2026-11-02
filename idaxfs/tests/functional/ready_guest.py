"""Exercise unknown/READY/COW on a resident view using existing source bindings."""
import ctypes as C
import errno
import json
import os
from pathlib import Path
import subprocess


def check(suite):
    page = 4096
    params = dict(s.split('=', 1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
    work = Path('/host') / params['idax.run']
    table = json.loads((work / 'child-3.json').read_text())
    blocks = json.loads((work / 'fixture.json').read_text())['blocks']
    missing = {blocks[p] * page for p in (2, 6)}
    extents, resolved = [], {}
    for e in table['extents']:
        end = e['logical'] + e['length']
        cuts = [e['logical']] + sorted(p for start in missing for p in (start, start + page)
            if e['logical'] < p < end) + [end]
        for left, right in zip(cuts, cuts[1:]):
            piece = dict(e, logical=left, offset=e['offset'] + left - e['logical'], length=right-left)
            if left in missing:
                resolved[left] = piece
                piece = dict(piece, offset=0, binding=2**64-1, generation=77)
            extents.append(piece)
    assert set(resolved) == missing
    backing = Path('/p06-ready-upper.img')
    with backing.open('wb') as f:
        f.truncate(table['length'])
    loop = subprocess.check_output(['losetup', '--find', '--show', str(backing)], text=True).strip()
    control = os.open('/dev/idax-control', os.O_RDWR)
    view = suite.create(control, dict(table, extents=extents))
    suite.a10.attach(control, view, loop)  # A14 installs resident_attach.
    root = suite.a10.mount(f'/dev/idax{view}', 'p06-ready')
    fd = os.open(root / 'dir/payload', os.O_RDWR)
    class Ready(C.Structure):
        _fields_ = [('id',C.c_uint32),('reserved',C.c_uint32),('view_generation',C.c_uint64),
                    ('token',C.c_uint64),('extent',suite.Extent)]
    def publish(p):
        e = suite.Extent(**resolved[blocks[p] * page])
        suite.ioctl(control, 13, Ready(view,0,table['generation'],77,e), False)
    for _ in range(3):
        assert os.pread(fd, page, 0) == suite.a10.EXPECTED[:page]
        suite.expect_error(lambda: os.pread(fd,page,2*page), {errno.EAGAIN})
        suite.expect_error(lambda: os.pread(fd,page,6*page), {errno.EAGAIN})
    suite.expect_error(lambda: os.pwrite(fd,b'x',2*page+1), {errno.EAGAIN})
    assert os.pwrite(fd,b'W'*page,2*page) == page
    suite.expect_error(lambda: publish(2), {errno.ESTALE})
    publish(6)
    publish(6)
    for _ in range(3):
        assert os.pread(fd,page,2*page) == b'W'*page
        assert os.pread(fd,page,6*page) == suite.a10.EXPECTED[6*page:7*page]
    assert os.pwrite(fd,b'X',6*page+19) == 1
    expected = bytearray(suite.a10.EXPECTED[6*page:7*page]); expected[19] = ord('X')
    assert os.pread(fd,page,6*page) == expected
    suite.expect_error(lambda: publish(6), {errno.ESTALE})
    os.fsync(fd)
    os.close(fd)
    suite.run('umount', str(root))
    suite.run('e2fsck', '-fn', f'/dev/idax{view}')
    suite.destroy(control, view)
    os.close(control)
    subprocess.run(['losetup','-d',loop],check=True)
    backing.unlink()
    print('P06_READY_PASS pending_eagain ready_cached full_cow_without_source late_ready_rejected',flush=True)
