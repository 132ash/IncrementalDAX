#!/usr/bin/env python3
"""Run the A11 mmap suite with one small KVM guest."""
import argparse
import fcntl
import json
from pathlib import Path
import re
import shutil
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'tests/guest/shared'))
from run import VM, fixture, initrd, save


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--profile', choices=('basic', 'kasan', 'kcsan'), default='basic')
    p.add_argument('--validation-dir', type=Path, default=ROOT / 'results/guest-mmap')
    p.add_argument('--reference', action='store_true', help='run stress on ordinary block ext4')
    p.add_argument('--kernel-append', default='', help='additional guest kernel parameters, recorded in summary')
    args = p.parse_args()
    args.validation_dir.mkdir(parents=True, exist_ok=True)
    (args.validation_dir / f'{args.profile}-summary.json').unlink(missing_ok=True)
    start = time.monotonic()
    work = ROOT / 'runtime/runs' / f'a11-{args.profile}-{time.time_ns()}'
    work.mkdir(parents=True)
    print(f'A11 artifacts: {work}', flush=True)
    with (ROOT / 'runtime/images/rootfs.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        manifest = fixture(work)
        immutable = {e['path']: Path(e['path']).read_bytes() for e in manifest['extents']}
        drives = [work / f'upper-{n}.data' for n in ('a', 'b')]
        for path in drives:
            with path.open('xb') as f:
                f.truncate(32 << 20)
        if args.reference:
            reference = work / 'reference.ext4'
            with reference.open('wb') as out:
                out.truncate(manifest['length'])
                for e in manifest['extents']:
                    out.seek(e['logical'])
                    out.write(immutable[e['path']][e['file_offset']:e['file_offset'] + e['length']])
            drives.append(reference)
        vm = None
        try:
            vm = VM(work, args.profile, initrd(work, 'A11'), suite='A11', drives=drives,
                    kernel_append=args.kernel_append)
            table = vm.manager.publish(manifest)
            table['stress_reference'] = args.reference
            save(work / 'table1.json', table)
            vm.qmp.execute('cont')
            if not args.reference:
                vm.wait('A11_FLUSH')
                flushed = json.loads(next(s.split('A11_FLUSH ', 1)[1] for s in vm.seen if 'A11_FLUSH ' in s))
                with drives[0].open('rb') as f:
                    f.seek(flushed['upper_offset'])
                    assert f.read(4096) == b'C' * 37 + b'n' * 31 + b'C' * (4096 - 68)
                save(work / 'host-checked.json', {})
            vm.wait('A11_GUEST_PASS')
            vm.process.wait(timeout=30)
            vm.reader.join(timeout=5)
            assert vm.process.returncode == 0
            log = vm.log.read_text()
            diagnostics = [line for line in log.splitlines() if re.search(
                r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular|blocked for more than', line)]
            for path, data in immutable.items():
                assert Path(path).read_bytes() == data
            reports = [json.loads(s.split('A11_REPORT ', 1)[1]) for s in log.splitlines() if 'A11_REPORT ' in s]
            assert len(reports) == 1
            save(work / 'summary.json', {'result': 'FAIL' if diagnostics else 'PASS', 'profile': args.profile,
                 'seconds': time.monotonic() - start, 'guest': reports[0],
                 'host_msync_bytes_equal': not args.reference,
                 'reference': args.reference, 'kernel_append': args.kernel_append,
                 'kernel_diagnostics': diagnostics,
                 'immutable_objects_unchanged': len(immutable)})
            assert not diagnostics, diagnostics
            print(f'A11_HOST_PASS profile={args.profile}', flush=True)
        finally:
            if vm:
                vm.close()
            for name in ('main.log', 'main-kvm.log', 'summary.json'):
                if (work / name).exists():
                    shutil.copy2(work / name, args.validation_dir / f'{args.profile}-{name}')


if __name__ == '__main__':
    main()
