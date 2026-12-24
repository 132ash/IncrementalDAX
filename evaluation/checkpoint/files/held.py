"""EPT diagnostic that retains the exact read-only guest VMA across host reclaim."""
import json
import shlex

from evaluation.workloads.runner.events import check
from .guest import FILE

# Bash keeps the coprocess pipes open across RPCs. No polling, extra touch or sleep.
READER = r'''
import hashlib, json, mmap, os, struct, sys, time
file = %r
fd = os.open(file, os.O_RDONLY)
assert os.fstat(fd).st_size == 4194304
assert open('/sys/module/native_cache/parameters/demand_batch').read().strip() == 'Y'
view = mmap.mmap(fd, 0, access=mmap.ACCESS_READ)
def vma():
    line, = [s for s in open('/proc/self/maps') if s.rstrip().endswith(' ' + file)]
    extent, perms, offset, device, inode, path = line.split()
    a,b = [int(s,16) for s in extent.split('-')]
    assert b-a == len(view) and perms == 'r--s' and int(offset,16) == 0
    assert int(inode) == os.fstat(fd).st_ino
    return a, b
original = vma()
def present():
    assert vma() == original
    try:
        with open('/proc/self/pagemap','rb',buffering=0) as pm:
            data = os.pread(pm.fileno(), 8192, original[0]//4096*8)
        return sum(entry >> 63 for entry, in struct.iter_unpack('Q',data)) if len(data)==8192 else None
    except OSError:
        return None
for phase in ('initial','reread'):
    if phase == 'reread':
        assert input() == 'read'
    before = present()
    pages = [None]*1024
    start = time.monotonic_ns()
    for i in range(1024):
        pages[i] = view[i*4096:(i+1)*4096]
        if not i:
            first = time.monotonic_ns()
    end = time.monotonic_ns()
    hashes = [hashlib.sha256(b''.join(pages[a:b])).hexdigest() for a,b in ((0,256),(256,768),(768,1024))]
    print(json.dumps(dict(phase=phase,first_ns=first-start,elapsed_ns=end-start,hashes=hashes,
                          pid=os.getpid(),same_vma=vma()==original,pte_before=before,pte_after=present())),
          flush=True)
view.close()
os.close(fd)
'''


async def read(p, phase):
    receive = 'IFS= read -r -t 45 response <&"${HOLD[0]}" && printf "%s\\n" "$response"'
    if phase == "initial":
        code = shlex.quote(READER % (FILE + "tiny"))
        command = 'coproc HOLD { python3 -IBS -c ' + code + '; }; reader=$HOLD_PID; ' + receive
    else:
        command = 'echo read >&"${HOLD[1]}" && ' + receive + ' && wait "$reader"'
    result = await p.b.exec(p.sid, dict(command=command, persistent=True, timeout=60))
    check(not result["exit_code"] and not result["stdout_truncated"], "held reader " + result["stderr"][-240:])
    record = json.loads(result["stdout"])
    check(record["phase"] == phase and record["same_vma"], "different guest mapping")
    return record
