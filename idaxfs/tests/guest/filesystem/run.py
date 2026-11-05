#!/usr/bin/env python3
"""Small real-KVM ext4 test against the full-page OverlayBD NBD backend."""
import argparse
import fcntl
import json
import mmap
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'tests/guest/shared'))
from run import VM, fixture, initrd, save
from runtime_table import RuntimeTable
from overlaybd import OverlayCheckpoint, OverlayService
from staging import StagedUpper
from nbd_fault import HeldWrite


def report(vm, marker):
    vm.wait(marker)
    return json.loads(next(s.split(marker + ' ', 1)[1] for s in reversed(vm.seen) if marker + ' ' in s))


def normalized_fixture(work):
    original = fixture(work)
    raw = work / 'prepared.ext4'
    # Assemble the existing test fixture once, outside the runtime/checkpoint.
    with raw.open('wb') as output:
        for e in original['extents']:
            with open(e['path'], 'rb') as source:
                source.seek(e['file_offset'])
                data = source.read(e['length'])
                assert len(data) == e['length']
                output.seek(e['logical'])
                output.write(data)
    subprocess.run([str(ROOT / 'target/debug/idax-filesystem-fixture'), str(raw), str(work / 'normalized')], check=True)
    return json.loads((work / 'normalized/manifest.json').read_text())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('basic', 'kasan', 'kcsan'), default='basic')
    parser.add_argument('--validation-dir', type=Path, default=ROOT / 'results/guest-filesystem/local')
    parser.add_argument('--stress', action='store_true')
    parser.add_argument('--collect-kcsan', action='store_true',
                        help='Complete independent validation after KCSAN races; report diagnostics separately')
    args = parser.parse_args()
    args.validation_dir.mkdir(parents=True, exist_ok=True)
    summary_path = args.validation_dir / f'{args.profile}-summary.json'
    summary_path.unlink(missing_ok=True)
    work = ROOT / 'runtime/runs' / f'a14-{args.profile[0]}-{time.time_ns()}'
    work.mkdir(parents=True)
    print(f'A14 artifacts: {work}', flush=True)
    vm = service = stage = relay = None
    started = time.monotonic()
    diagnostics = []
    def check_kernel_log(log):
        found = re.findall(r'^.*(?:WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular|blocked for more than).*$',
                           log, re.MULTILINE)
        assert not found or (args.collect_kcsan and args.profile == 'kcsan'
                             and all('BUG: KCSAN: data-race' in line for line in found)), found
        diagnostics.extend(found)
    with (ROOT / 'runtime/images/rootfs.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            manifest = normalized_fixture(work)
            service = OverlayService(ROOT / 'target/debug/idax-overlaybd', work / 'overlay', manifest['length'])
            relay = HeldWrite(service.data)
            child_drives = [work / f'child-{i}.data' for i in range(2)]
            for path in child_drives:
                with path.open('xb') as f:
                    f.truncate(manifest['length'])
            vm = VM(work, args.profile, initrd(work, 'A14'), suite='A14',
                    drives=[relay.drive, *child_drives], kernel_append='idax.stress=1' if args.stress else '')
            table = vm.manager.publish(manifest)
            save(work / 'table1.json', table)
            live = RuntimeTable(table)
            original_bindings = vm.qmp.execute('x-query-idax')
            stage = StagedUpper(service)
            controller = OverlayCheckpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                ROOT / 'target/debug/idax-control', vm.process.pid, service)
            controller.preload('view1')
            vm.qmp.execute('cont')
            logical = report(vm, 'A14_MMAP_CLEAN_READY')
            before_clean = next(p for p in service.call('status')['pages'] if p['logical'] == logical)
            save(work / 'clean-check.json', {})
            assert report(vm, 'A14_MMAP_READY') == logical
            after_clean = next(p for p in service.call('status')['pages'] if p['logical'] == logical)
            assert before_clean == after_clean, 'clean mmap page was written again'
            relay.logical = logical
            save(work / 'writeback-armed.json', {})
            assert relay.held.wait(15), 'background mmap writeback did not arrive'
            save(work / 'writeback-held.json', {})
            vm.wait('A14_MMAP_REDIRTY')
            relay.release.set()
            vm.wait('A14_MMAP_STABLE')
            status = service.call('status')
            receipt = next(p for p in status['pages'] if p['logical'] == logical)
            direct = os.open(status['path'], os.O_RDONLY | os.O_DIRECT)
            try:
                with mmap.mmap(-1, 4096) as buffer:
                    assert os.preadv(direct, [buffer], receipt['offset']) == 4096
                    assert buffer[37:68] == b'B' * 31
            finally:
                os.close(direct)
            save(work / 'writeback-verified.json', {})
            base = 'view1'
            rounds = []
            layers = [work / 'normalized/base/upper.data']
            for generation in (2, 3):
                prep = report(vm, 'A14_PREPARED')
                controller = OverlayCheckpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                    ROOT / 'target/debug/idax-control', vm.process.pid, service)
                state = stage.finalize()
                stage_metrics = dict(stage.metrics)
                upper = Path(state['path'])
                before = upper.read_bytes()
                handoff = controller.prepare_handoff(state, generation)
                if generation == 2:
                    source = dict(layer=state['prepared']['layer'], device=state['identity']['device'], inode=state['identity']['inode'])
                    anchor = next(b for b in vm.qmp.execute('x-query-idax', {'include-retired': True})
                                  if b.get('prepared') and b['layer'] == source['layer'])
                    more = {'layer': source['layer'], 'source-binding': anchor['index'],
                            'source-generation': anchor['generation'], 'ranges': [dict(index=1023,
                            generation=1, offset=(4<<30)-4096, length=4096, **{'file-offset': anchor['file-offset']})]}
                    try:
                        vm.qmp.execute('x-idax-prepare-more', dict(more, **{'source-generation': anchor['generation']+1}))
                    except RuntimeError:
                        pass
                    else:
                        raise AssertionError('stale source generation accepted')
                    extra = vm.qmp.execute('x-idax-prepare-more', more)
                    assert len(extra) == 1 and extra[0]['prepared'] and not extra[0]['ready']
                    try:
                        vm.qmp.execute('x-idax-activate', {'layer': source['layer'], 'device-id': source['device'], 'inode': source['inode']})
                    except RuntimeError:
                        pass
                    else:
                        raise AssertionError('mutable candidate was activated')
                    vm.qmp.execute('x-idax-cancel', {'layer': source['layer']})
                    assert not any(b.get('prepared') for b in vm.qmp.execute('x-query-idax', {'include-retired': True}))
                    handoff = controller.prepare_handoff(state, generation)
                txn = controller.begin_staged(generation, base, state, len(prep['changes']), handoff)
                save(work / f'reserved-{generation}.json', controller.stage_frame(handoff))
                assert report(vm, 'A14_DETACHED') == generation
                for fault in ('after-publish',):
                    try:
                        controller.commit(txn, fault=fault)
                    except RuntimeError as error:
                        assert str(error) == 'injected ' + fault, error
                    else:
                        raise AssertionError('fault injection did not fire')
                    # Lose all resident index/cache state at each publication
                    # boundary. The next attempt must recover durable roots.
                    worker = controller.storage_worker
                    worker.process.kill()
                    worker.process.wait(timeout=10)
                    controller = OverlayCheckpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                        ROOT / 'target/debug/idax-control', vm.process.pid, service)
                    controller.preload(base)
                delta = controller.commit(txn)
                assert upper.read_bytes()[:len(before)] == before
                assert upper.stat().st_ino == state['identity']['inode']
                assert upper.stat().st_mode & 0o222 == 0
                for old in original_bindings:
                    current = next(b for b in vm.qmp.execute('x-query-idax') if b['index'] == old['index'])
                    assert all(current[k] == old[k] for k in ('offset', 'file-offset', 'device', 'inode', 'generation', 'layer'))
                final_state = json.loads(txn.read_text())
                save(work / f'receipts-{generation}.json', [dict(logical=p['logical'], offset=p['offset']) for p in state['pages']])
                controller.activate_next(txn)
                # Controller interruption after epoch rotation must still
                # replay old publication before the guest INSTALL/ACK.
                controller = OverlayCheckpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                    ROOT / 'target/debug/idax-control', vm.process.pid, service)
                assert controller.commit(txn) == delta
                controller.activate_next(txn)
                save(work / f'install-{generation}.json', delta)
                assert report(vm, 'A14_INSTALLED') == generation
                delta = controller.export_delta(txn)
                live.apply(delta)
                save(work / f'child-{generation}.json', live.export())
                save(work / f'layout-{generation}.json', vm.qmp.execute('x-query-idax'))
                assert report(vm, 'A14_FINISHED') == generation
                worker = controller.storage_worker
                worker.process.kill()
                worker.process.wait(timeout=10)
                controller.preload(final_state['name'])
                controller.finish(generation)
                save(work / f'finished-{generation}.json', {})
                layers.append(upper)
                rounds.append(dict(generation=generation, private_pages=len(prep['changes']),
                    inode=state['identity']['inode'], body_copy_bytes=delta['body_copy_bytes'],
                    zero_pages=sum(p['offset'] is None for p in state['pages']),
                    overlaybd_tail_bytes=upper.stat().st_size - len(before)))
                rounds[-1]['staging'] = stage_metrics
                rounds[-1]['storage_worker_restarts'] = 2
                stage.close()
                stage = StagedUpper(service)
                base = final_state['name']
            vm.wait('A14_GUEST_PASS')
            vm.process.wait(timeout=30)
            vm.reader.join(timeout=5)
            assert vm.process.returncode == 0
            check_kernel_log(vm.log.read_text())
            # Independent stock OverlayBD stack reader materializes only a
            # validation artifact, never a runtime DAX body copy.
            restored = work / 'independent.ext4'
            subprocess.run([str(ROOT / 'target/debug/comparison-overlaybd-fixture'), 'unpack',
                str(restored), *map(str, layers)], check=True)
            vm.close()
            shutil.copy2(vm.log, args.validation_dir / f'{args.profile}-parent.log')
            reference = work / 'r'
            reference.mkdir()
            vm = VM(reference, args.profile, initrd(reference, 'A14'), suite='A14',
                    drives=[restored], kernel_append='idax.reference=1')
            vm.qmp.execute('cont')
            vm.wait('A14_REFERENCE_PASS')
            vm.wait('A14_GUEST_PASS')
            vm.process.wait(timeout=30)
            vm.reader.join(timeout=5)
            check_kernel_log(vm.log.read_text())
            shutil.copy2(vm.log, args.validation_dir / f'{args.profile}-reference.log')
            outcome = 'FUNCTIONAL_PASS_WITH_DIAGNOSTICS' if diagnostics else 'PASS'
            save(summary_path, dict(result=outcome, profile=args.profile,
                kernel_diagnostics=diagnostics,
                seconds=time.monotonic()-started, checkpoints=rounds,
                independent_overlaybd_reader=True, independent_e2fsck=True,
                retained_private_fsync=True, fd_vma_survived=True,
                mmap_background_redirty=True, clean_mmap_fsync_no_write=True,
                work=str(work)))
            print(f'A14_HOST_{outcome} profile={args.profile}', flush=True)
        finally:
            if vm:
                vm.close()
            if stage:
                stage.close()
            if relay:
                relay.close()
            if service:
                service.close()
            for name in ('main.log', 'main-kvm.log'):
                if (work / name).exists():
                    shutil.copy2(work / name, args.validation_dir / f'{args.profile}-{name}')
            if (work / 'overlay/service.log').exists():
                shutil.copy2(work / 'overlay/service.log', args.validation_dir / f'{args.profile}-service.log')


if __name__ == '__main__':
    main()
