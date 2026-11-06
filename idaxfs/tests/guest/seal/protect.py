#!/usr/bin/env python3
"""A sealed pool must reject a writable physical alias that predates sealing."""
import argparse
import json
from pathlib import Path
import resource
import sys
import time
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'tests/guest/shared'))
from run import VM,initrd,save
from pool import Pool

p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--output',type=Path,required=True)
p.add_argument('--preserve-ept',action='store_true')
a=p.parse_args()
a.output.mkdir(parents=True,exist_ok=True)
work=ROOT/'runtime/runs'/f'p17-protect-{time.time_ns()}'
work.mkdir()
script=(ROOT/'tests/guest/seal/guest_init.sh').read_text().replace('tests/guest/seal/guest_test.py','tests/guest/seal/protect_guest.py')
(work/'init.sh').write_text(script)
pool=Pool(4096,preserve_ept=a.preserve_ept)
vm=None
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
try:
 vm=VM(work,'basic',initrd(work,'P17',str((work/'init.sh').relative_to(ROOT))),suite='P17',kernel_append='iomem=relaxed i8042.nokbd i8042.noaux')
 binding=pool.bind(vm.qmp,writable=True)
 save(work/'pool.json',binding)
 vm.qmp.execute('cont')
 vm.wait('PROTECT_WRITABLE')
 assert pool.path.read_bytes()[0]==0x5a
 before=(work/'main-kvm.log').read_text()
 pool.seal(vm.qmp,binding)
 after=(work/'main-kvm.log').read_text()
 assert before==after,'sealing reconfigured KVM slots'
 save(work/'sealed.json',{})
 if a.preserve_ept:
  # QEMU's readonly RAM dispatch ignores the emulated write.
  vm.wait('PROTECT_WRITE_RETURNED 90')
  assert pool.path.read_bytes()[0]==0x5a
  save(a.output/'protection.json',dict(result='PASS',work=str(work),
      preserve_ept=True,unchanged_byte=0x5a,kvm_slot_updates=0,
      writable_alias_before_seal=True,software_write_blocked=True))
  print('PROTECTION_PASS',work,flush=True)
  sys.exit(0)
 # The failed access can stop all vCPUs before the UART drains the marker.
 deadline=time.monotonic()+10
 while True:
  status=vm.qmp.execute('query-status')['status']
  if status=='internal-error':break
  assert time.monotonic()<deadline,('write did not stop VM',status)
  time.sleep(.05)
 assert 'PROTECT_WRITE_RETURNED' not in vm.log.read_text()
 assert pool.path.read_bytes()[0]==0x5a
 save(a.output/'protection.json',dict(result='PASS',work=str(work),qemu_status=status,
     unchanged_byte=0x5a,kvm_slot_updates=0,writable_alias_before_seal=True))
 print('PROTECTION_PASS',work,flush=True)
finally:
 if vm:vm.close()
 pool.close()
