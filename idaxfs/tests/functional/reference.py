#!/usr/bin/env python3
"""Run the functional workload on native ext4 block or DAX."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
PREVIOUS = ROOT / 'tests/functional'
sys.path.insert(0, str(ROOT / 'tests/guest/shared'))
from run import VM, initrd


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--profile', choices=('basic', 'kasan', 'kcsan'), default='kcsan')
    parser.add_argument('--dax', action='store_true')
    parser.add_argument('--kernel-append', default='loglevel=8')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    work = ROOT / 'runtime/runs' / f'p09-reference-{time.time_ns()}'
    work.mkdir()
    subprocess.run(['cc', '-O2', '-static', '-pthread', '-Wall', '-Wextra',
                    str(PREVIOUS / 'direct_reference.c'), '-o',
                    str(ROOT / 'build/p08-direct-reference')], check=True)
    raw = work / 'reference.ext4'
    with raw.open('xb') as image:
        image.truncate(128 << 20)
    subprocess.run(['mkfs.ext4', '-q', '-F', '-b', '4096', str(raw)], check=True)
    script = work / 'init.sh'
    script.write_text((PREVIOUS / 'lifecycle_init.sh').read_text().replace(
        '/lifecycle_guest.py', '/reference_guest.py'))
    extra = ['-smp', '16', '-m', '2048']
    if args.dax:
        extra += ['-m', '2048,slots=8,maxmem=4096M', '-object',
                  f'memory-backend-file,id=pmem,mem-path={raw},size=128M,share=on',
                  '-device', 'virtio-pmem-pci,memdev=pmem']
    vm = VM(work, args.profile, initrd(work, 'A14', str(script.relative_to(ROOT))),
            suite='A14', drives=[] if args.dax else [raw],
            kernel_append=args.kernel_append + (' idax.native_dax=1' if args.dax else ''),
            extra_args=extra)
    try:
        vm.qmp.execute('cont')
        vm.wait('P08_REFERENCE_PASS', timeout=900)
        vm.wait('A14_GUEST_PASS')
        vm.process.wait(timeout=30)
        vm.reader.join(timeout=5)
        log = vm.log.read_text()
        diagnostics = re.findall(r'BUG: KCSAN: ([^\n]+)', log)
        summary = dict(result='FUNCTIONAL_PASS', kernel_diagnostics=diagnostics,
                       kernel_append=args.kernel_append,
                       work=str(work), kernel_sha256=hashlib.sha256(
                           (ROOT / f'build/kernel-{args.profile}/arch/x86/boot/bzImage').read_bytes()).hexdigest(),
                       block_device='/dev/pmem0' if args.dax else '/dev/vdb',
                       vcpus=16, ram_mib=2048, fsx_operations=100000,
                       fsstress_operations=32000, direct_writes=131072)
        (args.output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
        print(json.dumps(summary), flush=True)
    finally:
        vm.close()
        shutil.copyfile(vm.log, args.output / 'guest.log')


if __name__ == '__main__':
    main()
