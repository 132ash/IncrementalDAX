#!/usr/bin/env python3
"""Inspect the frozen memory cut with e2fsck and debugfs before resume."""
import argparse
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
spec = importlib.util.spec_from_file_location('seal_run', ROOT / 'tests/guest/seal/run.py')
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)
from memory_checkpoint import MemoryCheckpoint
import large_sharing as sharing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('basic', 'kasan', 'kcsan'), default='basic')
    parser.add_argument('--output', type=Path, default=ROOT / 'results/p17-stages/c')
    parser.add_argument('--persist', action='store_true')
    parser.add_argument('--fault', choices=('after-memory', 'during-data', 'after-root', 'after-ack'))
    parser.add_argument('--restart', action='store_true')
    parser.add_argument('--shared-mib', type=int, choices=(0, 256), default=0)
    parser.add_argument('--publication-loss', action='store_true',
                        help='Remove memory and unpublished epochs at the selected fault, then reopen durable roots')
    parser.add_argument('--sync-kind', choices=('fsync','fdatasync','dsync','block'), default='fsync')
    args = parser.parse_args()
    if args.publication_loss and not (args.persist and args.fault):
        parser.error('--publication-loss requires --persist and --fault')
    if args.shared_mib and not (args.persist and args.restart):
        parser.error('--shared-mib requires --persist --restart')
    args.output.mkdir(parents=True, exist_ok=True)
    work = ROOT / 'runtime/runs' / f'p17m-{args.profile[0]}-{time.time_ns()}'
    work.mkdir()
    print(work, flush=True)
    vm = service = pool = next_pool = None
    retained = None
    consumers = []
    branches = []
    shared_result = None
    try:
        manifest = sharing.fixture(ROOT, work, args.shared_mib) if args.shared_mib else s.filesystem.normalized_fixture(work)
        service = s.OverlayService(ROOT / 'target/debug/idax-overlaybd', work / 'overlay', manifest['length'])
        vm = s.VM(work, args.profile, s.initrd(work, 'P17M', 'tests/guest/memory/guest_init.sh'),
                  suite='P17M', drives=[service.drive], kernel_append='i8042.nokbd i8042.noaux ' +
                  ('idax.persist=1' if args.persist else '') + f' idax.sync_kind={args.sync_kind} idax.shared_mib={args.shared_mib}',
                  extra_args=['-machine', 'mem-merge=off'])
        table = vm.manager.publish(manifest)
        base_bindings = vm.qmp.execute('x-query-idax')
        s.save(work / 'table1.json', table)
        pool = s.Pool(manifest['length'], preserve_ept=True)
        binding = pool.bind(vm.qmp, writable=True)
        s.save(work / 'pool1.json', binding)
        controller = MemoryCheckpoint(work / 'checkpoint', service, manifest['catalog'], ROOT / 'target/debug/idax-control')
        if args.persist:
            s.save(work / 'publication-preparation.json', controller.prepare('view1'))
        vm.qmp.execute('cont')
        vm.wait('P17M_DIRTY')
        before = service.call('metrics')
        s.save(work / 'cut.json', {})
        cut = s.filesystem.report(vm, 'P17M_CUT')
        after = service.call('metrics')
        s.save(work / 'cut-metrics.json', dict(before=before, after=after, cut=cut))
        assert before['flush']['calls'] == after['flush']['calls'], (before, after)
        raw = work / 'memory.ext4'
        shutil.copyfile(work / 'prepared.ext4', raw)
        with pool.path.open('rb') as source, raw.open('r+b') as target:
            for logical in cut['pages']:
                source.seek(logical)
                data = source.read(4096)
                assert len(data) == 4096
                target.seek(logical)
                target.write(data)
        check = subprocess.run(['e2fsck', '-fn', str(raw)], capture_output=True, text=True)
        (work / 'e2fsck.log').write_text(check.stdout + check.stderr)
        assert check.returncode == 0, check.stdout + check.stderr
        def dump(name):
            target = work / ('read-' + name.replace('/', '_'))
            subprocess.run(['debugfs', '-R', f'dump /{name} {target}', str(raw)],
                           check=True, capture_output=True)
            return target.read_bytes()
        assert dump('dir/payload')[37:43] == b'MEMORY'
        assert dump('dir/payload')[4096+19:4096+27] == b'mmap-cut'
        assert dump('newdir/renamed') == dump('newdir/hardlink') == b'N' * (4096+97)
        listing = subprocess.check_output(['debugfs', '-R', 'ls -l /newdir', str(raw)], text=True)
        assert 'deleted' not in listing and 'renamed' in listing and 'link' in listing
        ack = durable_ack = None
        if args.persist:
            s.save(work / 'reserved.json', controller.stage_frame(binding, cut['pages'], 2, set(cut['registered'])))
        s.save(work / 'verified.json', {})
        if args.persist:
            vm.wait('P17M_DETACHED')
            pool.seal(vm.qmp, binding)
            live = s.RuntimeTable(table)
            live.apply(pool.delta(2, binding, cut['pages']))
            s.save(work / 'snapshot.json', live.export())
            hold = work / 'hold-save'
            hold.touch()
            ack = controller.publish(2, 'view1', pool, binding, cut['pages'], cut['dirty'], live.export(),
                                     hold=hold, fault=args.fault)
            retained = Path(json.loads((work / 'checkpoint/memory-2.json').read_text())['pool'])
            assert ack == controller.publish(2, 'view1', pool, binding, cut['pages'], cut['dirty'], live.export())
            next_pool = s.Pool(manifest['length'], preserve_ept=True)
            s.save(work / 'install.json', dict(next_pool=next_pool.bind(vm.qmp, writable=True)))
            vm.wait('P17M_RESUMED')
            vm.wait('P17M_ISOLATED')
            assert service.call('memory_status')['state'] == 'saving'
            if args.restart:
                vm.close(); vm = None
                service.close()
                pool.close(); pool = None
                next_pool.close(); next_pool = None
                service = s.OverlayService(ROOT / 'target/debug/idax-overlaybd', work / 'overlay', manifest['length'])
                controller = MemoryCheckpoint(work / 'checkpoint', service, manifest['catalog'], ROOT / 'target/debug/idax-control')
                requests = []
                logical = 0 if args.shared_mib else json.loads((work / 'fixture.json').read_text())['blocks'][1] * 4096
                restored = []
                for number in range(2):
                    child = work / f'c{number}'
                    child.mkdir()
                    s.save(child / 'table1.json', live.export())
                    branch = s.OverlayService(ROOT / 'target/release/idax-overlaybd', child / 'overlay', manifest['length']) if args.shared_mib else None
                    if branch: branches.append(branch)
                    consumer = s.VM(child, args.profile, s.initrd(child, 'P17M', 'tests/guest/memory/guest_init.sh'),
                        suite='P17M', drives=[branch.drive] if branch else [],
                        kernel_append=f'i8042.nokbd i8042.noaux idax.restore=1 idax.shared_mib={args.shared_mib} idax.branch={number}',
                        extra_args=['-machine', 'mem-merge=off'])
                    consumers.append(consumer)
                    consumer.manager.restore(base_bindings, [manifest])
                    with retained.open('rb') as source:
                        consumer.qmp.execute('getfd', {'fdname':'restore-pool'}, source.fileno())
                        consumer.qmp.execute('x-idax-pool', dict(index=binding['index'], generation=binding['generation'],
                            layer=binding['layer'], offset=binding['offset'], length=binding['length'],
                            fdname='restore-pool', writable=False))
                    if branch:
                        branch_pool = s.Pool(manifest['length'], preserve_ept=True)
                        branches.append(branch_pool)
                        s.save(child / 'pool1.json', branch_pool.bind(consumer.qmp, writable=True))
                    consumer.qmp.execute('cont')
                    restored.append(s.filesystem.report(consumer, 'P17M_RESTORED'))
                    if args.shared_mib: continue
                    fields = next(line.split() for line in Path(f'/proc/{consumer.process.pid}/maps').read_text().splitlines()
                                  if str(retained) in line)
                    hva = int(fields[0].split('-')[0], 16) + logical - int(fields[2], 16)
                    requests.append(dict(pid=consumer.process.pid, hvas=[hva]))
                if args.shared_mib:
                    memory_pfns = sharing.observe(ROOT, work, consumers, restored, 'memory')
                    assert memory_pfns[0] == memory_pfns[1]
                else:
                    s.save(work / 'sharing-request.json', requests)
                    observed = json.loads(subprocess.check_output(['sudo', '-n', 'python3', str(ROOT / 'benchmarks/support/host_pages.py'),
                        str(work / 'sharing-request.json')], text=True))
                    assert len({r['pages'][0]['pfn'] for r in observed}) == 1
                    s.save(work / 'sharing.json', observed)
            if not args.fault and not args.restart:
                s.save(work / 'sync.json', {})
                vm.wait('P17M_FSYNC_START')
                time.sleep(.15)
                assert not any('P17M_FSYNC_DONE' in line for line in vm.seen)
            hold.unlink()
            if args.fault:
                deadline = time.monotonic() + 30
                while service.call('memory_status')['state'] == 'saving':
                    assert time.monotonic() < deadline
                    time.sleep(.01)
                assert service.call('memory_status')['state'] == 'failed'
                if args.publication_loss:
                    vm.close(); vm = None
                    service.close(); service = None
                    pool.close(); pool = None
                    next_pool.close(); next_pool = None
                    retained.unlink(); retained = None
                    published = args.fault in ('after-root', 'after-ack')
                    if not published:
                        shutil.rmtree(work / 'overlay/epoch-1')
                    shutil.rmtree(work / 'overlay/epoch-2')
                    names = ['view1', 'memory-2'] if published else ['view1']
                    for name in names:
                        recovered = work / f'recovered-{name}.ext4'
                        subprocess.run([str(ROOT / 'target/debug/idax-read-view'), manifest['catalog'],
                                        name, str(recovered)], check=True)
                        expected = raw if name == 'memory-2' else work / 'prepared.ext4'
                        assert recovered.read_bytes() == expected.read_bytes()
                        checked = subprocess.run(['e2fsck', '-fn', str(recovered)], capture_output=True, text=True)
                        (work / f'recovered-{name}-e2fsck.log').write_text(checked.stdout + checked.stderr)
                        assert checked.returncode == 0
                    s.save(args.output / f'memory-loss-{args.fault}-{args.profile}.json', dict(
                        result='PASS', work=str(work), model='discard-unpublished-epochs',
                        memory_removed=True, recovered_roots=names, e2fsck=True, direct_bytes=True))
                    return
                service.call('memory_retry', request_id=ack['request_id'])
            durable_ack = controller.wait_durable(ack['request_id'])
            assert durable_ack['generation'] == ack['generation'] and durable_ack['durable_ns'] > ack['memory_ns']
            if args.fault:
                s.save(work / 'sync.json', {})
            if vm:
                vm.wait('P17M_FSYNC_DONE')
            # Expand only the durable OverlayBD layers, with no pool source.
            durable_raw = work / 'durable.ext4'
            subprocess.run([str(ROOT / 'target/debug/comparison-overlaybd-fixture'), 'unpack', str(durable_raw),
                            str(work / 'normalized/base/upper.data'), durable_ack['path']], check=True)
            subprocess.run(['e2fsck', '-fn', str(durable_raw)], check=True, capture_output=True)
            assert raw.read_bytes() == durable_raw.read_bytes()
            s.save(work / 'durable.json', durable_ack)
            if args.shared_mib:
                for consumer in consumers: s.save(consumer.work / 'durable-ready.json', {})
                reports = [s.filesystem.report(c, 'P17M_DURABLE_READ') for c in consumers]
                durable_pfns = sharing.observe(ROOT, work, consumers, reports, 'durable')
                assert durable_pfns == memory_pfns
                for consumer in consumers: s.save(consumer.work / 'cow.json', {})
                reports = [s.filesystem.report(c, 'P17M_PRIVATE') for c in consumers]
                private_pfns = sharing.observe(ROOT, work, consumers, reports, 'private')
                for index in range(1024):
                    assert len({memory_pfns[0][index], private_pfns[0][index], private_pfns[1][index]}) == 3
                assert private_pfns[0][1024:] == private_pfns[1][1024:] == memory_pfns[0][1024:]
                shared_result = dict(bytes=args.shared_mib << 20, pages=len(memory_pfns[0]),
                    shared_after_memory=True, same_after_durable=True, private_pages_per_vm=1024,
                    unchanged_shared_pages=len(memory_pfns[0])-1024, ksm=False, producer_exited=True)
            for consumer in consumers:
                s.save(consumer.work / 'done.json', {})
        for guest in ([vm] if vm else []) + consumers:
            guest.wait('P17M_GUEST_PASS')
            guest.process.wait(timeout=30)
            guest.reader.join(timeout=5)
            assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:', guest.log.read_text())
        suffix = ('persist-' + ('restart' if args.restart else args.fault or 'normal')) if args.persist else 'cut'
        if args.sync_kind != 'fsync': suffix += '-' + args.sync_kind
        if args.shared_mib: suffix += f'-{args.shared_mib}m'
        s.save(args.output / f'memory-{suffix}-{args.profile}.json', dict(result='PASS', work=str(work),
            prepare_ns=cut['prepare_ns'], pages=len(cut['pages']), persistent_flushes_during_cut=0,
            e2fsck=True, namespace_and_data=True, abort_and_fsync=not args.persist,
            memory_ack=ack, durable_ack=durable_ack, fsync_dependency=args.persist and not args.fault and not args.restart,
            sync_kind=args.sync_kind, service_restart=args.restart, producer_exit=args.restart, shared_consumers=len(consumers),
            sharing=shared_result))
    finally:
        if vm: vm.close()
        if service: service.close()
        if pool: pool.close()
        if next_pool: next_pool.close()
        for consumer in consumers: consumer.close()
        for branch in reversed(branches): branch.close()
        if retained: retained.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
