#!/usr/bin/env python3
"""Real KVM same-page sealing, P/Q isolation, and independent durable readback."""
import argparse
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'tests/guest/shared'))
from run import VM, initrd, save
sys.path.insert(0, str(ROOT / 'tests/guest/filesystem'))
spec = importlib.util.spec_from_file_location('filesystem_run', ROOT / 'tests/guest/filesystem/run.py')
filesystem = importlib.util.module_from_spec(spec)
spec.loader.exec_module(filesystem)
from overlaybd import OverlayCheckpoint, OverlayService
from staging import StagedUpper
from runtime_table import RuntimeTable
from pool import Pool


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--profile', choices=('basic', 'kasan', 'kcsan'), default='basic')
    p.add_argument('--output', type=Path, default=ROOT / 'results/p17-prototype')
    p.add_argument('--stress', action='store_true')
    p.add_argument('--preserve-ept', action='store_true')
    p.add_argument('--mapping-checks', action='store_true')
    p.add_argument('--core-stress', action='store_true')
    p.add_argument('--resident-pages', type=int, default=8192)
    p.add_argument('--prepare-pool', action='store_true')
    p.add_argument('--kernel', type=Path, help='Use a separate diagnostic kernel')
    p.add_argument('--kernel-append', default='', help='Additional diagnostic kernel parameters')
    args = p.parse_args()
    subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC',
                    str(ROOT / 'tests/guest/seal/touch.c'), '-o', str(ROOT / 'build/seal-probe.so')], check=True)
    args.output.mkdir(parents=True, exist_ok=True)
    work = ROOT / 'runtime/runs' / f'p17-{args.profile}-{time.time_ns()}'
    work.mkdir()
    print(work, flush=True)
    def resident(path, label):
        request = work / f'{label}-request.json'
        save(request, [str(path)])
        data = json.loads(subprocess.check_output(['sudo', '-n', 'python3',
            str(ROOT / 'benchmarks/support/resident_files.py'), str(request)], text=True))[0]
        save(work / f'{label}.json', data)
        return data
    pools, consumers, vm, service, stage = [], [], None, None, None
    try:
        manifest = filesystem.normalized_fixture(work)
        service = OverlayService(ROOT / 'target/debug/idax-overlaybd', work / 'overlay', manifest['length'])
        vm = VM(work, args.profile, initrd(work, 'P17', 'tests/guest/seal/guest_init.sh'),
                suite='P17', drives=[service.drive], kernel_path=args.kernel,
                kernel_append=f'i8042.nokbd i8042.noaux idax.resident={args.resident_pages} ' + ('idax.stress=1 ' if args.stress else '') +
                    ('idax.pool_prepare=1 ' if args.prepare_pool else '') +
                    ('idax.mapping=1 ' if args.mapping_checks else '') +
                    ('idax.core_stress=1 ' if args.core_stress else '') + args.kernel_append,
                extra_args=['-machine', 'mem-merge=off'])
        table = vm.manager.publish(manifest)
        save(work / 'table1.json', table)
        live = RuntimeTable(table)
        pool = Pool(manifest['length'], preserve_ept=args.preserve_ept)
        pools.append(pool)
        binding = pool.bind(vm.qmp, writable=True)
        if args.prepare_pool:
            preparation = pool.prepare(vm.qmp, binding, [(0, pool.length)], huge=True)
            save(work / 'pool-preparation.json', preparation)
            for bad in (dict(generation=binding['generation']+1), dict(layer=pool.layer+1),
                        dict(ranges=[dict(offset=0,length=(16<<20)+4096)]),
                        dict(ranges=[dict(offset=pool.length,length=4096)])):
                request = dict(index=binding['index'],generation=binding['generation'],layer=pool.layer,
                               ranges=[dict(offset=0,length=4096)])
                try: vm.qmp.execute('x-idax-prepare-pool', request | bad)
                except RuntimeError: pass
                else: raise AssertionError('invalid pool request accepted')
        try:
            vm.qmp.execute('x-idax-seal-pool', dict(index=binding['index'], generation=binding['generation']+1))
        except RuntimeError:
            pass
        else:
            raise AssertionError('stale pool seal accepted')
        saved_bindings = [binding]
        base_bindings = [b for b in vm.qmp.execute('x-query-idax') if not b.get('pool')]
        save(work / 'pool1.json', binding)
        controller = OverlayCheckpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                    ROOT / 'target/debug/idax-control', vm.process.pid, service)
        controller.preload('view1')
        stage = StagedUpper(service, budget=0)
        vm.qmp.execute('cont')
        rounds, base = [], 'view1'
        layers = [work / 'normalized/base/upper.data']
        for generation in (2, 3):
            prep = filesystem.report(vm, 'P17_PREPARED')
            status = stage.finalize()
            handoff = controller.prepare_handoff(status, generation)
            txn = controller.begin_staged(generation, base, status, prep['count'], handoff)
            save(work / f'reserved-{generation}.json', controller.stage_frame(handoff))
            assert filesystem.report(vm, 'P17_DETACHED') == generation
            host_before = resident(pool.path, f'host-before-{generation}')
            try:
                vm.qmp.execute('x-idax-unbind', dict(index=binding['index'], generation=binding['generation']))
            except RuntimeError:
                pass
            else:
                raise AssertionError('referenced pool was unbound')
            pool.seal(vm.qmp, binding)
            pool.seal(vm.qmp, binding)  # Exact replay.
            if args.prepare_pool:
                try:
                    vm.qmp.execute('x-idax-prepare-pool', dict(index=binding['index'],generation=binding['generation'],
                        layer=pool.layer,ranges=[dict(offset=0,length=4096)]))
                except RuntimeError: pass
                else: raise AssertionError('sealed pool preparation accepted')
            sealed = next(b for b in vm.qmp.execute('x-query-idax') if b['index'] == binding['index'])
            assert sealed['ept-sealed'] == args.preserve_ept
            try:
                controller.commit(txn, fault='after-publish')
            except RuntimeError as error:
                assert str(error) == 'injected after-publish'
            else:
                raise AssertionError('publication fault did not fire')
            controller = OverlayCheckpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                        ROOT / 'target/debug/idax-control', vm.process.pid, service)
            delta = controller.commit(txn)
            pool.release_writeback_cache(status['path'])
            controller.activate_next(txn)
            live.apply(pool.delta(generation, binding, [r['logical'] for r in status['pages']]))
            save(work / f'child-{generation}.json', live.export())
            pool = Pool(manifest['length'], preserve_ept=args.preserve_ept)
            pools.append(pool)
            binding = pool.bind(vm.qmp, writable=True)
            saved_bindings.append(binding)
            save(work / f'install-{generation}.json', dict(delta, next_pool=binding))
            rounds.append(filesystem.report(vm, 'P17_FINISHED'))
            host_after = resident(pools[-2].path, f'host-after-{generation}')
            assert host_before['pfns'] == host_after['pfns']
            rounds[-1]['host_preserved_pfns'] = host_before['resident_pages']
            controller.finish(generation)
            layers.append(Path(status['path']))
            # Independent OverlayBD expansion and ext4 structural validation.
            raw = work / f'snapshot-{generation}.ext4'
            subprocess.run([str(ROOT / 'target/debug/comparison-overlaybd-fixture'), 'unpack',
                            str(raw), *map(str, layers)], check=True)
            subprocess.run(['e2fsck', '-fn', str(raw)], check=True, capture_output=True)
            payload = work / f'payload-{generation}'
            subprocess.run(['debugfs', '-R', f'dump /dir/payload {payload}', str(raw)], check=True, capture_output=True)
            expected = bytearray(b'A' * 4096 + b'B' * (7*4096))
            # The original fixture replaces pages 1..5 when preparing its layers.
            original = work / 'original-payload'
            if not original.exists():
                subprocess.run(['debugfs', '-R', f'dump /dir/payload {original}', str(work / 'prepared.ext4')],
                               check=True, capture_output=True)
            expected = bytearray(original.read_bytes())
            expected[4096:8192] = bytes([generation+64]) * 4096
            expected[8192+37:8192+44] = b'partial'
            assert payload.read_bytes() == expected
            save(work / f'finished-{generation}.json', {})
            stage.close()
            base = f'checkpoint-{generation}'
            stage = StagedUpper(service, budget=0)
        vm.wait('P17_DRAINED', timeout=900)
        deadline = time.monotonic() + 10
        while any(b['refs'] for b in vm.qmp.execute('x-query-idax') if b.get('pool')):
            if time.monotonic() > deadline:
                raise AssertionError('pool references did not drain')
            time.sleep(.05)
        save(work / 'done.json', {})
        vm.wait('P17_GUEST_PASS')
        vm.process.wait(timeout=30)
        vm.reader.join(timeout=5)
        diagnostics = re.findall(r'^.*(?:WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular|blocked for more than).*$',
                                 vm.log.read_text(), re.MULTILINE)
        assert not diagnostics, diagnostics
        vm.close()
        stage.close(); stage = None
        service.close(); service = None
        # Keep shared objects alive after the producer and storage service exit.
        vm = None
        requests = []
        logical = json.loads((work / 'fixture.json').read_text())['blocks'][1] * 4096
        for number in range(4):
            child = work / f'child-{number}'
            child.mkdir()
            save(child / 'table1.json', live.export())
            consumer = VM(child, args.profile, initrd(child, 'P17', 'tests/guest/seal/guest_init.sh'), kernel_path=args.kernel,
                    suite='P17', kernel_append='i8042.nokbd i8042.noaux idax.restore=1',
                    extra_args=['-machine', 'mem-merge=off'])
            consumers.append(consumer)
            consumer.manager.restore(base_bindings, [manifest])
            for pool, binding in zip(pools[:-1], saved_bindings[:-1]):
                with pool.path.open('rb') as source:
                    consumer.qmp.execute('getfd', {'fdname': 'restore-pool'}, source.fileno())
                    consumer.qmp.execute('x-idax-pool', dict(index=binding['index'], generation=binding['generation'],
                        layer=binding['layer'], offset=binding['offset'], length=binding['length'],
                        fdname='restore-pool', writable=False))
            consumer.qmp.execute('cont')
            consumer.wait('P17_RESTORED')
            fields = next(line.split() for line in Path(f'/proc/{consumer.process.pid}/maps').read_text().splitlines()
                          if str(pools[-2].path) in line)
            hva = int(fields[0].split('-')[0], 16) + logical - int(fields[2], 16)
            requests.append(dict(pid=consumer.process.pid, hvas=[hva]))
        save(work / 'sharing-request.json', requests)
        sharing = json.loads(subprocess.check_output(['sudo', '-n', 'python3', str(ROOT / 'benchmarks/support/host_pages.py'),
                             str(work / 'sharing-request.json')], text=True))
        save(work / 'sharing.json', sharing)
        assert len({r['pages'][0]['pfn'] for r in sharing}) == 1
        assert all(not r['pages'][0]['ksm'] and r['pages'][0]['permissions'] == 'r--s' for r in sharing)
        assert sharing[0]['pages'][0]['pfn'] in host_after['pfns']
        for consumer in consumers:
            save(consumer.work / 'done.json', {})
            consumer.wait('P17_GUEST_PASS')
            consumer.process.wait(timeout=30)
            consumer.reader.join(timeout=5)
            assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:', consumer.log.read_text())
        save(args.output / f'{args.profile}.json', dict(result='PASS', work=str(work), rounds=rounds,
            stress=args.stress or args.core_stress, mapping_checks=args.mapping_checks,
            resident_pages=args.resident_pages,
            pool_preparation=args.prepare_pool,
            preserve_ept=args.preserve_ept, producer_exit=True, pool_references_drained=True,
            independent_overlaybd_content=True, e2fsck=True, sharing_vms=4, shared_host_pfn=sharing[0]['pages'][0]['pfn']))
    finally:
        if stage: stage.close()
        if vm: vm.close()
        for consumer in consumers: consumer.close()
        if service: service.close()
        for pool in pools: pool.close()


if __name__ == '__main__':
    main()
