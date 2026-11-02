#!/usr/bin/env python3
"""Kill VM and storage owner after fsync; seal recovered active delta and remount."""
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
from runtime_table import RuntimeTable


def completed(vm, marker):
    vm.wait(marker)
    vm.wait('A14_GUEST_PASS')
    vm.process.wait(timeout=30)
    vm.reader.join(timeout=5)
    assert vm.process.returncode == 0
    assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular', vm.log.read_text())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--validation-dir', type=Path, default=ROOT / 'results/guest-filesystem/recovery')
    args = parser.parse_args()
    args.validation_dir.mkdir(parents=True, exist_ok=True)
    (args.validation_dir / 'summary.json').unlink(missing_ok=True)
    work = ROOT / 'runtime/runs' / f'a14-cr-{time.time_ns()}'
    work.mkdir()
    manifest = json.loads((args.source / 'normalized/manifest.json').read_text())
    sources = [manifest] + [json.loads((args.source / f'checkpoint/delta-{g}.json').read_text()) for g in (2, 3)]
    layout = json.loads((args.source / 'layout-3.json').read_text())
    table = json.loads((args.source / 'child-3.json').read_text())
    vm = service = None
    try:
        service = OverlayService(ROOT / 'target/debug/idax-overlaybd', work / 'service', manifest['length'])
        vm = VM(work, 'basic', initrd(work, 'A14'), suite='A14', drives=[service.drive],
                kernel_append='idax.recovery=write')
        vm.manager.restore(layout, sources)
        save(work / 'table1.json', table)
        vm.qmp.execute('cont')
        vm.wait('A14_CRASH_DURABLE')
        # No guest freeze, unmount, upper seal or controller checkpoint.
        vm.process.kill()
        vm.process.wait(timeout=10)
        vm.reader.join(timeout=5)
        shutil.copy2(vm.log, args.validation_dir / 'killed-guest.log')
        vm.close(); vm = None
        service.process.kill()
        service.process.wait(timeout=10)
        service.close(); service = None
        service = OverlayService(ROOT / 'target/debug/idax-overlaybd', work / 'service', manifest['length'])
        fence = service.call('flush')
        active = service.call('status')
        assert active['pages']
        sealed = service.call('seal', epoch=fence['identity']['epoch'], sequence=fence['sequence'])
        changes = [dict(logical=p['logical'], offset=p['offset']) for p in sealed['pages']]
        save(work / 'changes.json', changes)
        recovered_name = f'recovery-{work.name}'
        subprocess.run([str(ROOT / 'target/debug/idax-control'), manifest['catalog'], 'checkpoint-3',
            recovered_name, sealed['path'], str(work / 'changes.json'), '4', str(work / 'delta.json')], check=True)
        delta_manifest = json.loads((work / 'delta.json').read_text())
        service.call('rotate', epoch=fence['identity']['epoch'] + 1)
        restored = work / 'r'
        restored.mkdir()
        vm = VM(restored, 'basic', initrd(restored, 'A14'), suite='A14', drives=[service.drive],
                kernel_append='idax.recovery=read')
        vm.manager.restore(layout, sources)
        delta = vm.manager.publish(delta_manifest)
        live = RuntimeTable(table)
        live.apply(delta)
        save(restored / 'table1.json', live.export())
        vm.qmp.execute('cont')
        completed(vm, 'A14_CRASH_RECOVERED')
        shutil.copy2(vm.log, args.validation_dir / 'recovered-guest.log')
        vm.close(); vm = None
        layers = [args.source / 'normalized/base/upper.data']
        layers += [Path(json.loads((args.source / f'checkpoint/txn-{g}.json').read_text())['old_upper']) for g in (2, 3)]
        layers.append(Path(sealed['path']))
        raw = work / 'independent.ext4'
        subprocess.run([str(ROOT / 'target/debug/comparison-overlaybd-fixture'), 'unpack',
            str(raw), *map(str, layers)], check=True)
        reference = work / 'ref'
        reference.mkdir()
        vm = VM(reference, 'basic', initrd(reference, 'A14'), suite='A14', drives=[raw],
                kernel_append='idax.recovery=reference')
        vm.qmp.execute('cont')
        completed(vm, 'A14_CRASH_REFERENCE_PASS')
        shutil.copy2(vm.log, args.validation_dir / 'independent-reader.log')
        save(args.validation_dir / 'summary.json', dict(result='PASS', vm_sigkill=True,
            service_sigkill=True, active_fsync_recovered=True, independent_overlaybd_reader=True,
            e2fsck_clean=True, recovered_pages=len(changes), work=str(work)))
        print('A14_CRASH_RECOVERY_PASS')
    finally:
        if vm:
            vm.close()
        if service:
            service.close()


if __name__ == '__main__':
    main()
