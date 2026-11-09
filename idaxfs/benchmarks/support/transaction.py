#!/usr/bin/env python3
"""Focused KVM comparison: A14 and stock AgentENV OverlayBD."""
import argparse
import gc
import hashlib
import fcntl
import json
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'benchmarks/support'))
from common import Profile, TimedQMP, report, a9
import checkpoint as cp
from runtime_table import RuntimeTable
import overlaybd as a14cp
from overlaybd import OverlayService, OverlayCheckpoint
from staging import StagedUpper
from pool import Pool
from metrics import ProcessMonitor, daemon_pid
from control_channel import host_channel
from image import create_branch
spec = importlib.util.spec_from_file_location('stock_overlaybd', ROOT / 'benchmarks/support/baseline.py')
stock = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stock)
OverlayBD = stock.OverlayBD


def prepare_stage_handoff(stage, controller, generation, previous, *, mode):
    if mode == 'runtime':
        return stage.prepare_handoff(controller, generation, previous)
    if mode != 'prepared':
        raise ValueError('unknown checkpoint preparation mode')
    # Explicit preparation follows application fsync and immediately precedes
    # PREPARE. Drain background maintenance before entering that boundary.
    started, cpu = time.perf_counter_ns(), time.thread_time()
    status = stage.finalize(compact=True)
    handoff = controller.prepare_handoff(status, generation, previous)
    stage.metrics['handoff_calls'] += 1
    stage.metrics['handoff_pages'] += sum(row[2] // 4096 for row in handoff['ranges'])
    stage.metrics['handoff_ms'] += (time.perf_counter_ns() - started) / 1e6
    stage.metrics['handoff_cpu_seconds'] += time.thread_time() - cpu
    return handoff


def run_one(parent, manifest, args, system):
    if getattr(args, 'completion_mode', 'durable') == 'memory':
        from memory_transaction import run_one as memory_run
        return memory_run(parent, manifest, args, system)
    work = parent / system
    work.mkdir()
    a9.save(work / 'config.json', {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()} | dict(system=system))
    vm = daemon = service = stage = monitor = channel = None
    pools = []
    pool = pool_binding = next_pool = next_binding = None
    layers, preparation = [], {}
    rows, access, access_io = [], [], {}
    samples = []
    try:
        upper = work / 'upper.data'
        if system == 'a14':
            start = time.perf_counter_ns()
            subprocess.run([str(ROOT / 'target/release/idax-filesystem-fixture'), str(parent / 'initial.ext4'), str(work / 'normalized')], check=True)
            preparation['normalize_ms'] = (time.perf_counter_ns() - start) / 1e6
            manifest = json.loads((work / 'normalized/manifest.json').read_text())
            preparation['image_prepare_ms'] = preparation['normalize_ms']
            instance_start = time.perf_counter_ns()
            preparation['branch'] = create_branch(manifest['catalog'], work / 'catalog', args.control_bin)
            manifest['catalog'] = preparation['branch']['catalog']
            preparation['base_layer_bytes'] = (work / 'normalized/base/upper.data').stat().st_size
            layers = [work / 'normalized/base/upper.data']
            service = OverlayService(args.service_bin, work / 'overlay', manifest['length'])
            drive = service.drive
        elif system == 'dax':
            with upper.open('xb') as f:
                f.truncate(args.mib << 20)
            drive = upper
        else:
            raw = parent / 'initial.ext4'
            daemon = OverlayBD(work, raw, args.io_engine)
            drive = daemon.device
        # cache=none bypasses host block-device page cache in the OverlayBD arm.
        # Both arms have identical guest kernel, VMM, CPU/RAM and drive settings.
        vm = a9.VM(work, 'basic', a9.initrd(work, 'CMP', 'benchmarks/guest/guest_init.sh'),
            suite='CMP', drives=[drive], drive_cache='none', kernel_path=args.kernel, extra_args=['-machine', 'mem-merge=off',
                '-device', 'virtio-serial-pci', '-chardev',
                f'socket,id=bench,path={work / "control.sock"},server=on,wait=off',
                '-device', 'virtserialport,chardev=bench,name=idax-bench'])
        channel = vm.control_channel = host_channel(work)
        handoff_prepared = None
        handoff_pending = None
        live_stage = []
        def event(name, value):
            nonlocal handoff_prepared, handoff_pending
            if name == 'CMP_IO_BOUNDARY':
                from io_observation import observe
                channel.send('io-boundary.json', observe(value, work, monitor, service))
                return True
            if name == 'CMP_WRITE_BOUNDARY':
                from write_diagnostics import host_boundary
                host_boundary(vm, channel, value,
                              service.pid if service else daemon_pid(daemon.process.pid, 'uvm-ublk-daemon'),
                              pool, pool_binding)
                return True
            if name == 'CMP_STAGE':
                if handoff_pending is not None or value['generation'] != runtime.generation + 1:
                    raise ValueError('overlapping or stale runtime stage request')
                handoff_pending = prepare_stage_handoff(stage, preload_ctl,
                    value['generation'], handoff_prepared, mode=value['mode'])
                channel.send(f"stage-{value['generation']}.json", preload_ctl.stage_frame(handoff_pending))
                return True
            if name == 'CMP_STAGED':
                if (handoff_pending is None or value['generation'] != runtime.generation + 1 or
                        value['revision'] != handoff_pending['revision'] or
                        value['pages'] != handoff_pending['pages']):
                    raise ValueError('runtime stage acknowledgement mismatch')
                handoff_prepared, handoff_pending = handoff_pending, None
                live_stage.append(dict(value))
                return True
            if name != 'CMP_SAMPLE':
                return False
            value['host_ns'] = time.monotonic_ns()
            if service:
                value['backend'] = service.call('metrics')
            samples.append(value)
            return True
        channel.on_event = event
        def publish(name, value):
            a9.save(work / name, value)
            channel.send(name, value)
        if system != 'overlaybd':
            table = vm.manager.publish(manifest)
            runtime = RuntimeTable(table)
            a9.save(work / 'table1.json', table)
            a9.save(work / 'layout-1.json', vm.qmp.execute('x-query-idax'))
        if system == 'a14' and getattr(args, 'inplace_seal', False):
            pool = Pool(manifest['length'], preserve_ept=getattr(args, 'preserve_ept', False))
            pools.append(pool)
            pool_binding = pool.bind(vm.qmp, writable=True)
            a9.save(work / 'pool1.json', pool_binding)
            next_pool = Pool(manifest['length'], preserve_ept=getattr(args, 'preserve_ept', False))
            pools.append(next_pool)
            next_binding = next_pool.bind(vm.qmp, writable=True)
        if service and not args.no_stage:
            stage = StagedUpper(service, budget=0 if pool else args.stage_mib << 20)
        if service and args.preload:
            preload_ctl = OverlayCheckpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                args.control_bin, vm.process.pid, service)
            preload_start = time.perf_counter_ns()
            preload_ctl.preload('view1')
            preparation['storage_preload_ms'] = (time.perf_counter_ns() - preload_start) / 1e6
        monitor = ProcessMonitor(dict(qemu=vm.process.pid, controller=os.getpid(),
            **({'backend': service.pid} if service else {}),
            **({'storage_worker': preload_ctl.storage_worker.process.pid} if service and args.preload else {}),
            **({'backend': daemon_pid(daemon.process.pid, 'uvm-ublk-daemon')} if daemon else {})),
            retain_last=getattr(args, 'resource_detail', False))
        gc.collect()
        gc.freeze()
        if service:
            preparation['instance_start_ms'] = (time.perf_counter_ns() - instance_start) / 1e6
        vm.qmp.execute('cont')
        if args.access:
            access = report(vm, 'CMP_ACCESS')
            access_io = report(vm, 'CMP_ACCESS_IO')
        base = 'view1'
        qmp = TimedQMP(vm.qmp)
        original = (cp.durable, cp.subprocess.run, cp.BindingManager.publish, cp.Checkpoint._writers_revoked)
        for generation in range(2, args.rounds + 2):
            prep = report(vm, 'CMP_PREPARED')
            assert prep['generation'] == generation
            if handoff_pending is not None:
                raise ValueError('checkpoint started before runtime stage acknowledgement')
            profile = Profile()
            if system != 'overlaybd':
                resource_before = monitor.read()
                qmp.profile = Profile()
                original_a14_durable = a14cp.durable
                original_a14_many = getattr(a14cp, 'durable_many', None)
                cp.durable = lambda *a, **kw: profile.time('durable', original[0], *a, **kw)
                a14cp.durable = cp.durable
                if original_a14_many:
                    a14cp.durable_many = lambda *a, **kw: profile.time('durable_group', original_a14_many, *a, **kw)
                cp.subprocess.run = lambda *a, **kw: profile.time('storage', original[1], *a, **kw)
                cp.BindingManager.publish = lambda *a, **kw: profile.time('publish', original[2], *a, **kw)
                cp.Checkpoint._writers_revoked = lambda *a, **kw: profile.time('writer_check', original[3], *a, **kw)
                try:
                    if service:
                        index_bytes_before_tail = (Path(manifest['catalog']) / 'nodes.data').stat().st_size
                        if stage:
                            status = profile.time('stage_finalize', stage.finalize, compact=prep.get('staged', False))
                        else:
                            status = profile.time('stage_finalize', service.call, 'status')
                        original_service_call = service.call
                        service.call = lambda op, **kw: profile.time('service_' + op, original_service_call, op, **kw)
                        upper = Path(status['path'])
                        before_size = upper.stat().st_size
                        ctl = OverlayCheckpoint(work / 'checkpoint', qmp, manifest['catalog'],
                            args.control_bin, vm.process.pid, service,
                            compact_handoff=getattr(args, 'compact_handoff', False) and not prep.get('staged'))
                    else:
                        ctl = cp.Checkpoint(work / 'checkpoint', qmp, manifest['catalog'],
                            args.control_bin, vm.process.pid)
                    begin_options = dict(status=status) if service else {}
                    if prep.get('staged'):
                        prepared_nodes_before_cut = handoff_prepared['prepared_nodes'] if handoff_prepared else 0
                        handoff_prepared = profile.time('tail_prepare', ctl.prepare_handoff, status, generation, handoff_prepared)
                        txn = profile.time('begin', ctl.begin_staged, generation, base, status, prep['count'], handoff_prepared)
                        publish(f'reserved-{generation}.json', ctl.stage_frame(handoff_prepared))
                    else:
                        txn = profile.time('begin', ctl.begin, generation, base, upper, prep['changes'], **begin_options)
                        publish(f'reserved-{generation}.json', {})
                    assert report(vm, 'CMP_DETACHED') == generation
                    if pool:
                        profile.time('seal_pool', pool.seal, qmp, pool_binding)
                    delta = profile.time('commit', ctl.commit, txn)
                    if pool:
                        delta['next_pool'] = next_binding
                    if service:
                        state = ctl.transaction(txn)
                        if not ctl.compact_handoff and not prep.get('staged'):
                            publish(f'receipts-{generation}.json', state['changes'])
                        profile.time('activate_next', ctl.activate_next, txn)
                        assert upper.stat().st_ino == status['identity']['inode']
                        assert upper.stat().st_mode & 0o222 == 0
                        layers.append(upper)
                finally:
                    cp.durable, cp.subprocess.run, cp.BindingManager.publish, cp.Checkpoint._writers_revoked = original
                    a14cp.durable = original_a14_durable
                    if original_a14_many:
                        a14cp.durable_many = original_a14_many
                    if service and 'original_service_call' in locals():
                        service.call = original_service_call
                if service and ctl.compact_handoff:
                    channel.send(f'handoff-{generation}.bin', ctl.handoff)
                else:
                    publish(f'install-{generation}.json', delta)
            else:
                profile.time('restack_rpc', daemon.checkpoint, generation)
                # Explicit power-loss durability supplement to stock restack:
                # it appends/renames but does not fsync all new files/directories.
                def durable():
                    snapshot = dict(lowers=[dict(file=str(work / 'packed/base.data'))] +
                        [dict(file=str(work / f'sealed-{g}.data')) for g in range(2, generation + 1)],
                        upper={}, resultFile=str(work / f'snapshot-{generation}-result.txt'))
                    # Publish a recoverable named view as AgentENV's snapshot
                    # wrapper does; a sealed data file alone is not a view.
                    config_path = work / f'snapshot-{generation}.json'
                    with config_path.open('x') as f:
                        json.dump(snapshot, f)
                        f.flush()
                        os.fsync(f.fileno())
                    for path in [work / f'sealed-{generation}.data', work / 'active/upper.data',
                                 work / 'active/upper.index', work / 'active', work]:
                        fd = os.open(path, os.O_RDONLY)
                        try:
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                profile.time('durability_supplement', durable)
                publish(f'install-{generation}.json', {})
            row = report(vm, 'CMP_FINISHED')
            if pool:
                # Publication and application resume are complete. Releasing
                # the redundant file cache belongs to post-cut maintenance.
                profile.time('release_writeback_cache', pool.release_writeback_cache, upper)
            if system != 'overlaybd':
                if prep.get('staged'):
                    delta = profile.time('export_delta', ctl.export_delta, txn)
                if pool:
                    positions = [logical + page * 4096
                        for logical, members in sorted(handoff_prepared['members'].items())
                        for page in range(64) if members & (1 << page)]
                    delta.update(pool.delta(generation, pool_binding, positions))
                profile.time('runtime_update', runtime.apply, delta)
            row['host_ms'] = dict(profile.ms)
            row['operation_ms'] = row['prepare_ms'] + row['thaw_ms']
            if system != 'overlaybd':
                row['operation_ms'] += sum(row[k] for k in ('dump_ms', 'detach_ms', 'install_ms', 'receipts_ms'))
                row['operation_ms'] += sum(profile.ms[k] for k in ('begin', 'commit', 'stage_finalize', 'tail_prepare', 'activate_next', 'seal_pool'))
                row['post_resume_cache_release_ms'] = profile.ms.get('release_writeback_cache', 0)
                row['resources_during_host_handoff'] = monitor.delta(resource_before, monitor.read())
                row['body_copy_bytes'] = delta['body_copy_bytes']
                row['index_append_bytes'] = delta['index_append_bytes']
                if service:
                    row['staging'] = dict(stage.metrics) if stage else None
                    row['live_stage'] = [entry for entry in live_stage if entry['generation'] == generation]
                    row['overlaybd_tail_bytes'] = upper.stat().st_size - before_size
                    row['sealed_data_pages'] = status['receipt_pages'] if prep.get('staged') else len(status['pages'])
                    row['sealed_sequence'] = status['sequence']
                    row['sealed_identity'] = status['identity']
                    row['service_status'] = status
                    row['zero_pages'] = 0 if prep.get('staged') else sum(p['offset'] is None for p in status['pages'])
                    row['tail_prepare_ms'] = profile.ms.get('tail_prepare', 0)
                    row['tail_index_bytes'] = (Path(manifest['catalog']) / 'nodes.data').stat().st_size - index_bytes_before_tail
                    row['tail_nodes'] = status['prepared']['prepared_nodes'] - prepared_nodes_before_cut if prep.get('staged') else None
                    row['tail_pages'] = sum(e[2] // 4096 for e in handoff_prepared['ranges']) if prep.get('staged') else None
                    handoff_prepared = None
                    if stage:
                        stage.close()
                        stage = StagedUpper(service, budget=0 if pool else args.stage_mib << 20)
                row['qmp_calls'] = dict(qmp.profile.calls)
                row['qmp_ms'] = dict(qmp.profile.ms)
                storage = json.loads((work / f'checkpoint/delta-{generation}.json').read_text())
                row['storage_ms'] = storage['storage_ms']
                row['save_detail'] = storage.get('save_detail')
                ctl.finish(generation)
                a9.save(work / f'table{generation}.json', runtime.export())
                a9.save(work / f'layout-{generation}.json', vm.qmp.execute('x-query-idax'))
                state = json.loads(txn.read_text())
                if not service:
                    upper = Path(state['new_upper'])
                base = state['name']
                if pool:
                    pool, pool_binding = next_pool, next_binding
                    if generation < args.rounds + 1:
                        next_pool = Pool(manifest['length'], preserve_ept=getattr(args, 'preserve_ept', False))
                        pools.append(next_pool)
                        next_binding = next_pool.bind(vm.qmp, writable=True)
            else:
                row['operation_ms'] += sum(profile.ms.values())
            rows.append(row)
            a9.save(work / f'checkpoint-{generation}-metrics.json', row)
            publish(f'finished-{generation}.json', {})
        trajectory = report(vm, 'CMP_TRACE_DONE') if args.trajectory != 'none' else None
        writes = []
        report(vm, 'CMP_DRAINED')
        if system != 'overlaybd':
            if pools:
                deadline = time.monotonic() + 10
                while any(b['refs'] for b in vm.qmp.execute('x-query-idax')):
                    if time.monotonic() >= deadline:
                        raise AssertionError('pool references did not drain')
                    time.sleep(.05)
            assert all(b['refs'] == 0 for b in vm.qmp.execute('x-query-idax'))
        publish('done.json', {})
        resources = monitor.finish()
        monitor = None
        vm.wait('CMP_GUEST_PASS')
        vm.process.wait(timeout=30)
        vm.reader.join(timeout=5)
        assert vm.process.returncode == 0
        assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular', vm.log.read_text())
        # Check each immutable OverlayBD checkpoint independently, not just the live device.
        if system in ('overlaybd', 'a14'):
            expected = bytearray(b'Q' * args.bench_pages * 4096)
            for r, generation in enumerate(range(2, args.rounds + 2)):
                if system == 'overlaybd':
                    snapshot = json.loads((work / f'snapshot-{generation}.json').read_text())
                    frozen_layers = [e['file'] for e in snapshot['lowers']]
                else:
                    frozen_layers = layers[:generation]
                frozen = work / f'frozen-{generation}.ext4'
                subprocess.run([str(ROOT / 'target/release/comparison-overlaybd-fixture'), 'unpack', str(frozen), *map(str, frozen_layers)], check=True)
                subprocess.run(['e2fsck', '-fn', str(frozen)], check=True, stdout=subprocess.DEVNULL)
                data = work / 'extracted-bench'
                subprocess.run(['debugfs', '-R', f'dump /bench {data}', str(frozen)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                pages = rows[r]["pages"]
                first = (r * 13) % (args.bench_pages - pages + 1)
                expected[first * 4096:(first + pages) * 4096] = bytes([65 + r % 26]) * pages * 4096
                assert data.read_bytes() == expected
                if rows[r].get('application'):
                    data = work / 'extracted-printer'
                    subprocess.run(['debugfs', '-R', f'dump /prettier/src/language-js/printer-estree.js {data}', str(frozen)],
                        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    assert hashlib.sha256(data.read_bytes()).hexdigest() == rows[r]['application']['printer_sha256']
                    data.unlink()
                for name, digest in rows[r].get('trajectory', {}).get('expected_hot_sha256', {}).items():
                    data = work / 'extracted-data'
                    subprocess.run(['debugfs', '-R', f'dump /{name} {data}', str(frozen)],
                        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    with data.open('rb') as source:
                        assert hashlib.sha256(source.read(8 << 20)).hexdigest() == digest
                    data.unlink()
                if args.discard_verified_images:
                    (work / 'extracted-bench').unlink(missing_ok=True)
                    frozen.unlink()
        return dict(result='PASS', system=system, work=str(work), rounds=rows, trajectory=trajectory, samples=samples, access=access, access_io=access_io, writes=writes, preparation=preparation, resources=resources,
            independently_verified_snapshots=args.rounds if system in ('overlaybd', 'a14') else 0)
    finally:
        gc.unfreeze()
        if monitor:
            monitor.finish()
        if stage:
            stage.close()
        if channel:
            channel.close()
        if vm:
            vm.close()
            shutil.copy2(vm.log, args.output / f'{args.label}-{system}-guest.log')
        if service:
            service.close()
            shutil.copy2(work / 'overlay/service.log', args.output / f'{args.label}-a14-service.log')
        for pool in pools:
            pool.close()
        if daemon:
            daemon.close()
            shutil.copy2(work / 'ublk.log', args.output / f'{args.label}-ublk.log')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mib', type=int, default=32)
    p.add_argument('--pages', type=int, default=64)
    p.add_argument('--write-api', choices=('pwrite','mmap'), default='mmap')
    p.add_argument('--bench-pages', type=int, default=4096)
    p.add_argument('--rounds', type=int, default=3)
    p.add_argument('--repeat', type=int, default=0)
    p.add_argument('--access', action='store_true')
    p.add_argument('--preload', action=argparse.BooleanOptionalAction, default=True, help='preload persistent storage worker before guest resumes')
    p.add_argument('--stage-mib', type=int, default=8, help='bounded host staging cache budget')
    p.add_argument('--application-root', type=Path, help='prepared Prettier fixture; requires exactly four rounds')
    p.add_argument('--trajectory', choices=('none', 'sustained', 'burst'), default='none')
    p.add_argument('--warmup-seconds', type=float, default=20)
    p.add_argument('--epoch-seconds', type=float, default=10)
    p.add_argument('--warm-pages', type=int, default=0, help='touch at most this many changed mapped pages before resume')
    p.add_argument('--control-bin', type=Path, default=ROOT / 'target/release/idax-control')
    p.add_argument('--service-bin', type=Path, default=ROOT / 'target/release/idax-overlaybd')
    p.add_argument('--kernel', type=Path, default=ROOT / 'build/kernel-basic/arch/x86/boot/bzImage')
    p.add_argument('--io-engine', type=int, choices=(0, 2), default=0)
    p.add_argument('--presync', action='store_true')
    p.add_argument('--async-checkpoint', action=argparse.BooleanOptionalAction, default=True)
    p.add_argument('--inplace-seal', action='store_true', help='write into shared epoch pages and preserve PTEs at durable publication')
    p.add_argument('--preserve-ept', action='store_true', help='require host KVM sealing that retains secondary mappings')
    p.add_argument('--resource-detail', action='store_true', help='retain the last live process CPU sample')
    p.add_argument('--completion-mode', choices=('durable','memory'), default='durable')
    p.add_argument('--post-resume-seconds', type=float, default=0)
    p.add_argument('--measure-copy', action='store_true')
    p.add_argument('--guest-main-cpu', type=int, default=0)
    p.add_argument('--next-fsync', action='store_true')
    p.add_argument('--runtime-stage', action=argparse.BooleanOptionalAction, default=True,
                   help='stage checkpoint ranges once per second during active trajectories')
    p.add_argument('--scenarios', action='store_true', help='three checkpoints each: small prepared, large prepared, large immediate')
    p.add_argument('--no-stage', action='store_true')
    p.add_argument('--systems', nargs='+', choices=('a14', 'dax', 'overlaybd'), default=['a14', 'overlaybd'])
    p.add_argument('--discard-verified-images', action='store_true', help='remove generated raw snapshot images after independent verification')
    p.add_argument('--output', type=Path, default=ROOT / 'results/current/benchmark')
    args = p.parse_args()
    if args.inplace_seal and (not args.async_checkpoint or args.no_stage or not args.preload):
        p.error('--inplace-seal requires staged checkpoint and preload')
    if args.preserve_ept and not args.inplace_seal:
        p.error('--preserve-ept requires --inplace-seal')
    if args.completion_mode == 'memory' and (args.systems != ['a14'] or not args.preserve_ept or args.presync or args.trajectory != 'none'):
        p.error('memory requires a14, preserve-ept and an immediate isolated workload')
    if args.scenarios:
        args.rounds = 9
    args.label = f'{args.mib}m-{args.pages}p-{args.bench_pages}b-{args.repeat}-io{args.io_engine}'
    args.label += '-' + args.write_api
    args.label += '-async' if args.async_checkpoint else '-legacy'
    args.label += '-inplace' if args.inplace_seal else ''
    args.label += '-memory' if args.completion_mode == 'memory' else ''
    args.label += '-scenarios' if args.scenarios else ''
    args.label += '-sync' if args.presync else ''
    args.label += '-nostage' if args.no_stage else ''
    args.label += '-noruntime-stage' if not args.runtime_stage else ''
    if args.application_root and (args.rounds != 4 or args.trajectory != 'none'):
        p.error('Prettier requires four rounds and no synthetic trajectory')
    args.method_version = 5
    args.control_transport = 'virtio-serial-json'
    if args.warmup_seconds < 0 or args.epoch_seconds <= 0:
        p.error('invalid trajectory duration')
    if args.trajectory == 'burst' and args.epoch_seconds != 10:
        p.error('burst replay requires a ten-second cycle')
    if args.async_checkpoint and args.warm_pages:
        p.error('--warm-pages requires --no-async-checkpoint')
    if args.stage_mib < 0 or args.warm_pages < 0:
        p.error('staging and warmup budgets must be nonnegative')
    for name in ('control_bin', 'service_bin', 'kernel'):
        setattr(args, name, getattr(args, name).resolve())
    if not 0 < args.pages <= args.bench_pages or args.rounds < 1:
        p.error('require 0 < pages <= bench-pages and rounds >= 1')
    if len(set(args.systems)) != len(args.systems):
        p.error('duplicate systems')
    if any((args.output / f'{args.label}{suffix}').exists() for suffix in ('.json', '.json.gz')):
        p.error('result exists; choose a fresh output directory or repeat number')
    args.output.mkdir(parents=True, exist_ok=True)
    parent = ROOT / 'runtime/runs' / f'p04-{time.time_ns()}'
    parent.mkdir()
    print(f'CMP artifacts: {parent}', flush=True)
    with (ROOT / 'runtime/images/rootfs.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        manifest = a9.fixture(parent, image_mib=args.mib, bench_pages=args.bench_pages)
        with (parent / 'initial.ext4').open('wb') as output:
            output.truncate(manifest['length'])
            for e in manifest['extents']:
                with open(e['path'], 'rb') as source:
                    source.seek(e['file_offset'])
                    data = source.read(e['length'])
                    assert len(data) == e['length']
                    output.seek(e['logical'])
                    output.write(data)
        # Rotate all three positions; reversing alone leaves the middle arm fixed.
        offset = args.repeat % len(args.systems)
        systems = args.systems[offset:] + args.systems[:offset]
        results = [run_one(parent, manifest, args, system) for system in systems]
        a9.save(args.output / f'{args.label}.json', dict(result='PASS', config={k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
            work=str(parent), systems=results))


if __name__ == '__main__':
    main()
