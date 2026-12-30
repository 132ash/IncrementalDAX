"""Independent C4 diagnostic. Census ordinary pages on S and verify both splits."""
import json

from ..events import check
from evaluation.workloads.tasks.c4.c4_release import RELEASES, LIMITS

# Newly mapped private ranges have no PTEs. mincore checks the file cache
# without accessing the payload. A non-owner can get a fabricated all-ones
# vector, and DAX entries cannot be interpreted as ordinary cached folios.
SAMPLE = r"""
import ctypes as c, json, mmap, os, stat, sys
lib = c.CDLL(None, use_errno=True)
lib.mincore.argtypes = (c.c_void_p, c.c_size_t, c.c_void_p)
assert mmap.PAGESIZE == 4096
rows = []
for j in range(int(sys.argv[1])):
    for kind in ('train', 'valid'):
        with open(f'/app/{kind}-{j}.bin', 'rb') as f:
            s = os.fstat(f.fileno())
            assert stat.S_ISREG(s.st_mode) and s.st_uid == os.geteuid() and s.st_size > 0
            pages = (s.st_size + 4095) // 4096
            bits = (c.c_ubyte * pages)()
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_COPY) as view:
                address = c.addressof(c.c_char.from_buffer(view))
                if lib.mincore(address, s.st_size, bits):
                    raise OSError(c.get_errno())
            rows.append(dict(block=j, kind=kind, size=s.st_size, pages=pages,
                             resident=sum(x & 1 for x in bits)))
print(json.dumps(rows))
"""


RESTORE = r"""
from hashlib import sha256
import json, sys
from pathlib import Path
base = Path('/app')
restored, count, total = sha256(), 0, 0
for j in range(int(sys.argv[1])):
    rows = json.loads((base / f'block-{j}.json').read_bytes())
    with open(base / f'train-{j}.bin', 'rb') as train, open(base / f'valid-{j}.bin', 'rb') as valid:
        for name, _, selected, pos, n, digest in rows:
            f = valid if selected else train
            assert f.tell() == pos and n > 0
            data = f.read(n)
            assert len(data) == n and sha256(data).hexdigest() == digest
            restored.update(name.encode() + b'\0' + sha256(data).digest())
            count += 1
            total += len(data)
        assert not train.read(1) and not valid.read(1)
print(count, total, restored.hexdigest())
"""


class ReleaseAudit:
    def __init__(self, arm):
        self.census = arm == "S"

    async def start(self, path):
        if not self.census or path.name.startswith('cut'):
            return
        blocks = int(path.parent.removeprefix('cut')) + 1
        result = await path.b.command('exec', path.sid, '--', 'python3', '-I', '-S', '-B',
                                      '-c', SAMPLE, str(blocks))
        rows = json.loads(result['stdout'])
        check(not result['stderr'] and len(rows) == blocks * 2, "incomplete release census")
        event, = (e for e in path.e.rows if e['kind'] == 'FORK' and e['branch_id'] == path.name)
        event['release_cache'] = rows

    async def before(self, path, op, row):
        pass

    async def after(self, path, op, row, result):
        pass

    async def retire(self, path):
        # Wave completion guarantees that no delivery consumes this extra I/O.
        if path.name != f'r{RELEASES - 1}m{LIMITS[-1]}':
            return
        result = await path.b.command('exec', path.sid, '--', 'python3', '-I', '-S', '-B',
                                      '-c', RESTORE, str(RELEASES))
        digest = result['stdout'].strip()
        check(not result['stderr'] and digest == '9898 817461269 '
              'bfa54d6eecd7a3d2a4840eddffb58eedd979627f5c6e88b8a5c8b7cb306a9d7c',
              "release payload mismatch")
        event, = (e for e in path.e.rows if e['kind'] == 'VERIFY' and e['branch_id'] == path.name)
        event['release_restored'] = digest
