#!/usr/bin/env python3
"""A12 real KVM checkpoint handshake and recoverable host fault injection."""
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
from checkpoint import Checkpoint
from runtime_table import RuntimeTable
from bindings import BindingManager, CAPACITY
from qmp import QMPError


def report(vm, marker):
    vm.wait(marker)
    return json.loads(next(s.split(marker + ' ', 1)[1] for s in reversed(vm.seen) if marker + ' ' in s))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--profile', choices=('basic', 'kasan', 'kcsan'), default='basic')
    p.add_argument('--validation-dir', type=Path, default=ROOT / 'results/guest-checkpoint')
    args = p.parse_args()
    args.validation_dir.mkdir(parents=True, exist_ok=True)
    (args.validation_dir / f'{args.profile}-summary.json').unlink(missing_ok=True)
    start = time.monotonic()
    work = ROOT / 'runtime/runs' / f'a12-{args.profile}-{time.time_ns()}'
    work.mkdir(parents=True)
    print(f'A12 artifacts: {work}', flush=True)
    with (ROOT / 'runtime/images/rootfs.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        manifest = fixture(work)
        immutable = {e['path']: Path(e['path']).read_bytes() for e in manifest['extents']}
        drives = [work / f'upper-{n}.data' for n in ('parent', 'child1', 'child2')]
        for path in drives:
            with path.open('xb') as f:
                f.truncate(32 << 20)
        vm = None
        try:
            vm = VM(work, args.profile, initrd(work, 'A12'), suite='A12', drives=drives)
            table = vm.manager.publish(manifest)
            save(work / 'table1.json', table)
            runtime_table = RuntimeTable(table)
            original_bindings = vm.qmp.execute('x-query-idax')
            vm.qmp.execute('cont')
            upper, base = drives[0], 'view1'
            rounds = []
            for generation in (2, 3):
                prep = report(vm, 'A12_PREPARED')
                assert prep['generation'] == generation
                controller = Checkpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                                        ROOT / 'target/debug/idax-control', vm.process.pid)
                txn = controller.begin(generation, base, upper, prep['changes'])
                # Address/record capacity is checked before irreversibly detaching.
                try:
                    controller.reserve([{}] * (CAPACITY // 4096 + 1))
                except ValueError:
                    pass
                else:
                    raise AssertionError('capacity exhaustion accepted')
                save(work / f'reserved-{generation}.json', {})
                assert report(vm, 'A12_DETACHED') == generation
                identity = (upper.stat().st_dev, upper.stat().st_ino)
                bytes_before = upper.read_bytes()
                for fault in ('after-seal', 'after-bind', 'after-publish'):
                    try:
                        controller.commit(txn, fault=fault)
                    except RuntimeError as exc:
                        assert str(exc) == 'injected ' + fault
                    else:
                        raise AssertionError('fault hook did not fire')
                    # Restart the controller after each failure; actual QMP
                    # queries, stable transaction and immutable inode drive replay.
                    controller = Checkpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                                            ROOT / 'target/debug/idax-control', vm.process.pid)
                if generation == 2:
                    class RejectBind:
                        def execute(self, name, args=None, fd=None):
                            if name == 'x-idax-bind-ranges':
                                ranges = [dict(r) for r in args['ranges']]
                                ranges[0]['offset'] += 1
                                args = dict(args, ranges=ranges)
                            return vm.qmp.execute(name, args, fd)
                    partial = json.loads((work / 'checkpoint/delta-2.json').read_text())
                    # Use a released temporary record to force a real bind call.
                    manager = BindingManager(vm.qmp)
                    last = next(b for b in manager.bindings if b['layer'] == partial['sealed_layer'])
                    manager.unbind(last)  # guest is paused, no view has installed it
                    try:
                        BindingManager(RejectBind()).publish(partial)
                    except QMPError:
                        pass
                    else:
                        raise AssertionError('VMM accepted unaligned binding')
                delta = controller.commit(txn)
                assert (upper.stat().st_dev, upper.stat().st_ino) == identity
                assert upper.read_bytes() == bytes_before
                immutable[str(upper)] = bytes_before
                now = vm.qmp.execute('x-query-idax')
                for old in original_bindings:
                    current = next(b for b in now if b['index'] == old['index'])
                    for key in ('offset', 'file-offset', 'device', 'inode', 'generation', 'layer'):
                        assert current[key] == old[key]
                runtime_table.apply(delta)
                save(work / f'install-{generation}.json', delta)
                assert report(vm, 'A12_INSTALLED') == generation
                # Full child serialization is outside the parent's pause.
                table = runtime_table.export()
                save(work / f'child-{generation}.json', table)
                assert report(vm, 'A12_FINISHED') == generation
                controller.finish(generation)
                controller.finish(generation)
                assert not json.loads((work / 'checkpoint/published.json').read_text())['guest_pending']
                save(work / f'finished-{generation}.json', {})
                rounds.append({'generation': generation, 'sealed_inode': identity[1],
                               'private_pages': len(prep['changes']), 'index_append_bytes': delta['index_append_bytes'],
                               'body_copy_bytes': delta['body_copy_bytes'], 'bindings': len(now),
                               'sealed_allocated_bytes': upper.stat().st_blocks * 512,
                               'catalog_bytes': (Path(manifest['catalog']) / 'catalog.json').stat().st_size,
                               'faults_recovered': ['after-seal', 'after-bind', 'after-publish']})
                state = json.loads(txn.read_text())
                upper, base = Path(state['new_upper']), state['name']
            vm.wait('A12_GUEST_PASS')
            vm.process.wait(timeout=30)
            vm.reader.join(timeout=5)
            assert vm.process.returncode == 0
            log = vm.log.read_text()
            assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular|blocked for more than', log)
            for path, data in immutable.items():
                assert Path(path).read_bytes() == data
            reports = [json.loads(s.split('A12_REPORT ', 1)[1]) for s in log.splitlines() if 'A12_REPORT ' in s]
            assert len(reports) == 1
            layout = original_bindings + [b for g in (2, 3)
                for b in json.loads((work / f'checkpoint/bindings-{g}.json').read_text())]
            vm.close()
            restart = work / 'restart'
            restart.mkdir()
            recovered_upper = restart / 'upper.data'
            with recovered_upper.open('xb') as f:
                f.truncate(32 << 20)
            save(restart / 'table1.json', table)
            save(restart / 'restore.json', {})
            vm = VM(restart, args.profile, initrd(restart, 'A12'), suite='A12', drives=[recovered_upper])
            assert vm.qmp.execute('x-query-idax') == []
            sources = [manifest] + [json.loads((work / f'checkpoint/delta-{g}.json').read_text()) for g in (2, 3)]
            vm.manager.restore(layout, sources)
            vm.manager.restore(layout, sources)
            vm.qmp.execute('cont')
            vm.wait('A12_RESTORED')
            vm.wait('A12_GUEST_PASS')
            vm.process.wait(timeout=30)
            vm.reader.join(timeout=5)
            assert vm.process.returncode == 0
            assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular', vm.log.read_text())
            shutil.copy2(vm.log, args.validation_dir / f'{args.profile}-restart.log')
            save(work / 'summary.json', {'result': 'PASS', 'profile': args.profile,
                 'seconds': time.monotonic() - start, 'guest': reports[0], 'checkpoints': rounds,
                 'immutable_objects_unchanged': len(immutable), 'fixed_dax_devices': 1, 'fixed_upper_devices': 3,
                 'vmm_restart_bindings_rebuilt_before_run': True, 'real_bind_rejection_recovered': True})
            print(f'A12_HOST_PASS profile={args.profile}', flush=True)
        finally:
            if vm:
                vm.close()
            for name in ('main.log', 'main-kvm.log', 'summary.json'):
                if (work / name).exists():
                    shutil.copy2(work / name, args.validation_dir / f'{args.profile}-{name}')


if __name__ == '__main__':
    main()
