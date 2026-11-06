"""Exercise hardware protection through a deliberately writable physical alias."""
import json
import mmap
import os
from pathlib import Path
import sys
sys.path.insert(0, '/host/tests/guest/shared')
from guest_test import wait_file

params = dict(s.split('=',1) for s in Path('/proc/cmdline').read_text().split() if '=' in s)
work = Path('/host') / params['idax.run']
binding = wait_file(work / 'pool.json')
device = next(p for p in Path('/sys/bus/pci/devices').iterdir()
    if (p/'vendor').read_text().strip() == '0x1b36' and (p/'device').read_text().strip() == '0x0015')
base = int((device/'resource').read_text().splitlines()[2].split()[0],16)
fd = os.open('/dev/mem', os.O_RDWR)
with mmap.mmap(fd,4096,offset=base+binding['offset']) as page:
    page[0] = 0x5a
    assert page[0] == 0x5a
    print('PROTECT_WRITABLE {}',flush=True)
    wait_file(work/'sealed.json')
    assert page[0] == 0x5a
    print('PROTECT_ATTEMPT {}',flush=True)
    page[0] = 0xa5
    print('PROTECT_WRITE_RETURNED',page[0],flush=True)
os.close(fd)
