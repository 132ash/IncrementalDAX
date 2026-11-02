#!/usr/bin/env python3
"""Four real KVM children: source identity, host PFN sharing and independent COW."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'tests/guest/shared'))
from run import VM, initrd, save
from overlaybd import OverlayService


def report(vm, marker):
    vm.wait(marker)
    return json.loads(next(s.split(marker + ' ', 1)[1] for s in reversed(vm.seen) if marker + ' ' in s))


def inspect(work, vms, reports):
    requests = []
    for vm, guest in zip(vms, reports):
        hvas = []
        for gfn in guest['gfns']:
            reply = vm.qmp.execute('human-monitor-command', {'command-line': f'gpa2hva {hex(gfn * 4096)}'})
            hvas.append(int(re.search(r'is (0x[0-9a-f]+)', reply)[1], 16))
        requests.append(dict(pid=vm.process.pid, hvas=hvas))
    save(work / 'requests.json', requests)
    return json.loads(subprocess.check_output(['sudo', '-n', 'python3',
        str(ROOT / 'benchmarks/host_pages.py'), str(work / 'requests.json')]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='completed A14 run directory')
    parser.add_argument('--validation-dir', type=Path, default=ROOT / 'results/guest-filesystem/sharing')
    args = parser.parse_args()
    args.validation_dir.mkdir(parents=True, exist_ok=True)
    work = ROOT / 'runtime/runs' / f's14-{time.time_ns()}'
    work.mkdir()
    manifest = json.loads((args.source / 'normalized/manifest.json').read_text())
    sources = [manifest] + [json.loads((args.source / f'checkpoint/delta-{g}.json').read_text()) for g in (2, 3)]
    vms, services, reports = [], [], []
    try:
        for child, generation in enumerate((2, 3, 3, 3)):
            directory = work / str(child)
            directory.mkdir()
            table = json.loads((args.source / f'child-{generation}.json').read_text())
            layout = json.loads((args.source / f'layout-{generation}.json').read_text())
            if child == 3:
                for e in table['extents']: e['offset'] += 64 << 20
                for b in layout: b['offset'] += 64 << 20
            service = OverlayService(ROOT / 'target/debug/idax-overlaybd', directory / 'overlay', table['length'])
            services.append(service)
            save(directory / 'table1.json', table)
            save(directory / 'config.json', dict(child=child, generation=generation))
            vm = VM(directory, 'basic', initrd(directory, 'A14'), suite='A14',
                drives=[service.drive], kernel_append='idax.sharing=1', extra_args=['-machine', 'mem-merge=off'])
            vms.append(vm)
            vm.manager.restore(layout, sources)
            vm.qmp.execute('cont')
            reports.append(report(vm, 'A14_SHARE_READY'))
        before = inspect(work, vms, reports)
        groups = {}
        for vm in before:
            for page in vm['pages']:
                assert not page['ksm'] and page['inode'] and page['permissions'] == 'r--s'
                groups.setdefault((page['device'], page['inode'], page['file_offset']), set()).add(page['pfn'])
        assert all(len(pfns) == 1 for pfns in groups.values())
        assert len({vm['pages'][0]['pfn'] for vm in before}) == 1
        assert len({vm['pages'][1]['pfn'] for vm in before}) == 2
        assert reports[2]['gfns'][1] != reports[3]['gfns'][1]
        for vm in vms: save(vm.work / 'cow.json', {})
        changed = [report(vm, 'A14_SHARE_COW') for vm in vms]
        after = inspect(work, vms, changed)
        assert len({vm['pages'][1]['pfn'] for vm in after}) == 4
        assert len({r['value'] for r in changed}) == 4
        for old, new in zip(before, after):
            assert all(old['pages'][i]['pfn'] == new['pages'][i]['pfn'] for i in range(8) if i != 1)
        for vm in vms: save(vm.work / 'done.json', {})
        for vm in vms:
            vm.wait('A14_GUEST_PASS')
            vm.process.wait(timeout=30)
            vm.reader.join(timeout=5)
            assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:', vm.log.read_text())
        save(args.validation_dir / 'summary.json', dict(result='PASS', generations=[2, 3, 3, 3],
            unique_sources=len(groups), unique_cow_pfns=4, before=before, after=after,
            distinct_gpa_same_host_pfn=True, qemu_mem_merge=False,
            shared_pages_ksm=any(p['ksm'] for vm in before for p in vm['pages']),
            cow_pages_ksm=[vm['pages'][1]['ksm'] for vm in after],
            host_ksm_run=int(Path('/sys/kernel/mm/ksm/run').read_text()), work=str(work)))
        print('A14_SHARING_PASS')
    finally:
        for n, vm in enumerate(vms):
            vm.close()
            shutil.copy2(vm.log, args.validation_dir / f'child-{n}.log')
        for service in services: service.close()


if __name__ == '__main__':
    main()
