"""Extra, untimed checks on one disposable child after both held-VMA read windows."""
import json
from .guest import FILE
from evaluation.checkpoint.run import python
from evaluation.workloads.runner.events import check


SCRIPT = r"""
import concurrent.futures, hashlib, json, mmap, os, threading
p = %r
page = 4096
n = 1024 * page
fd = os.open(p, os.O_RDWR)
def pagesum(data):
    return [hashlib.sha256(data[i:j]).hexdigest() for i,j in ((0,1<<20),(1<<20,3<<20),(3<<20,n))]
expected = bytearray(os.pread(fd, n, 0))
assert len(expected) == n and pagesum(expected) == %r
alias = p + '.other'
os.link(p, alias)
other = os.open(alias, os.O_RDONLY)
assert os.fstat(fd).st_ino == os.fstat(other).st_ino
shared = os.dup(other)
assert os.pread(other, page, n - 37) == expected[-37:] and os.pread(other, page, n) == b''
assert os.pread(other, 31, page-9) == expected[page-9:page+22]
with mmap.mmap(other, n, access=mmap.ACCESS_READ) as left, \
     mmap.mmap(shared, 64*page, access=mmap.ACCESS_READ, offset=page) as right:
    assert left[:4*page] == expected[:4*page] and right[:3*page] == expected[page:4*page]
    # Two readers share one file position state. A writer changes a disjoint
    # byte range that both existing shared mappings will verify after join.
    start = threading.Barrier(3, timeout=10)
    def reader(handle, positions):
        start.wait()
        for i in positions:
            assert os.pread(handle, page, i*page) == expected[i*page:(i+1)*page]
    def writer():
        start.wait()
        for i in range(4, 48):
            data = bytes([i])*41
            off = i*page+123
            assert os.pwrite(fd, data, off) == len(data)
            expected[off:off+len(data)] = data
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        jobs = [pool.submit(reader, other, range(64,544)),
                pool.submit(reader, shared, range(1023,543,-1)), pool.submit(writer)]
        for f in jobs:
            f.result()
    assert left[:] == expected and right[:] == expected[page:65*page]
    for i in range(64):
        assert os.pread(other,page,i*page) == expected[i*page:(i+1)*page]
    end = 20*page+47
    os.ftruncate(fd, end)
    assert os.pread(other, page, end-47) == expected[end-47:end]
    assert left[:end] == expected[:end] and os.pread(shared,page,end) == b''
    os.ftruncate(fd, n)
    expected[end:] = bytes(n-end)
    assert os.pread(shared,n,0) == expected and left[:] == expected
    assert right[:] == expected[page:65*page]
os.unlink(alias)
for handle in (shared,other,fd):
    os.close(handle)
print(json.dumps(dict(complete=True, bytes=n, interleaved=960, patches=44, tail=47)))
"""


async def exercise(p, hashes):
    result = json.loads(await python(p, SCRIPT % (FILE + "tiny", hashes)))
    check(result == dict(complete=True, bytes=4194304, interleaved=960, patches=44, tail=47),
          "alias, read/write or EOF mismatch")
    return result

