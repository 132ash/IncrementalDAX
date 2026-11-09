#!/usr/bin/env python3
"""Measure unique data/cache PFNs and PSS at the same workload phase for one and four KVM guests."""
import argparse
from contextlib import contextmanager, nullcontext
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'benchmarks/support'))
from common import a9, report
from baseline import OverlayBD
from overlaybd import OverlayService, OverlayCheckpoint
from staging import StagedUpper
from pool import Pool
from metrics import daemon_pid

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def ksm_disabled():
    path = Path('/sys/kernel/mm/ksm/run')
    previous = path.read_text().strip()
    try:
        subprocess.run(['sudo', '-n', 'tee', str(path)], input='0\n', text=True,
                       stdout=subprocess.DEVNULL, check=True)
        assert path.read_text().strip() == '0'
        yield
    finally:
        subprocess.run(['sudo', '-n', 'tee', str(path)], input=previous+'\n', text=True,
                       stdout=subprocess.DEVNULL, check=True)


@contextmanager
def isolated_reclaim_group():
    """Charge only this probe and its descendants to a temporary memory cgroup."""
    original = Path('/sys/fs/cgroup') / Path('/proc/self/cgroup').read_text().strip().split('::', 1)[1].lstrip('/')
    group = Path('/sys/fs/cgroup') / f'idax-memory-{os.getpid()}'
    subprocess.run(['sudo', '-n', 'mkdir', str(group)], check=True)
    try:
        subprocess.run(['sudo', '-n', 'tee', str(group / 'cgroup.procs')], input=str(os.getpid())+'\n',
                       text=True, stdout=subprocess.DEVNULL, check=True)
        yield
    finally:
        subprocess.run(['sudo', '-n', 'tee', str(original / 'cgroup.procs')], input=str(os.getpid())+'\n',
                       text=True, stdout=subprocess.DEVNULL, check=True)
        subprocess.run(['sudo', '-n', 'rmdir', str(group)], check=True)


def reclaim_probe():
    group = Path('/sys/fs/cgroup') / Path('/proc/self/cgroup').read_text().strip().split('::', 1)[1].lstrip('/')
    assert group.name == f'idax-memory-{os.getpid()}'
    def state():
        return dict(current_bytes=int((group/'memory.current').read_text()),
            statistics={k:int(v) for k,v in (line.split() for line in (group/'memory.stat').read_text().splitlines())})
    before = state()
    # Reclaim this experiment's pages only. EAGAIN is measured when protected
    # or non-swappable pages prevent satisfying the complete request.
    script = "import os,sys,json,time\np=sys.argv[1]\nt=time.monotonic_ns()\nerror=0\ntry:\n f=os.open(p,os.O_WRONLY)\n try: os.write(f,b'67108864 swappiness=0')\n finally: os.close(f)\nexcept OSError as e: error=e.errno\nprint(json.dumps(dict(errno=error,elapsed_ms=(time.monotonic_ns()-t)/1e6)))"
    result = json.loads(subprocess.check_output(['sudo','-n','python3','-c',script,str(group/'memory.reclaim')],text=True))
    return dict(cgroup=str(group), requested_bytes=64 << 20, swappiness=0,
                before=before, after=state(), **result)


def observed(work, vms, reports, backing, backends, pools=()):
    requests = []
    for vm, guest in zip(vms, reports):
        # Check every guest physical address, including non-contiguous ordinary RAM.
        hvas = []
        # RAM and the DAX aperture retain their HVA for the VM's lifetime.
        cache = getattr(vm, '_observed_hvas', {})
        for gfn in guest['gfns']:
            if gfn not in cache:
                answer = vm.qmp.execute('human-monitor-command', {'command-line': f'gpa2hva {hex(gfn * 4096)}'})
                cache[gfn] = int(re.search(r'is (0x[0-9a-f]+)', answer)[1], 16)
            hvas.append(cache[gfn])
        vm._observed_hvas = cache
        requests.append(dict(pid=vm.process.pid, hvas=hvas))
    a9.save(work / 'requests.json', requests)
    pages = json.loads(subprocess.check_output(['sudo', '-n', 'python3', str(ROOT / 'benchmarks/support/host_pages.py'), str(work / 'requests.json')]))
    paths = {p.resolve() for root in backing for p in ([root] if root.is_file() else root.rglob('*'))
             if p.is_file() and p.suffix in ('.data', '.index', '.json')}
    unique = {}
    for p in paths:
        st = p.stat()
        unique.setdefault((st.st_dev, st.st_ino), p)
    a9.save(work / 'files.json', [str(p) for p in unique.values()])
    files = json.loads(subprocess.check_output(['sudo', '-n', 'python3', str(ROOT / 'benchmarks/support/resident_files.py'), str(work / 'files.json')]))
    a9.save(work / 'pools.json', [str(pool.path) for pool in pools])
    pool_files = json.loads(subprocess.check_output(['sudo', '-n', 'python3', str(ROOT / 'benchmarks/support/resident_files.py'), str(work / 'pools.json')])) if pools else []
    guest_pfns = {p['pfn'] for vm in pages for p in vm['pages']}
    host_pfns = {pfn for f in files for pfn in f['pfns']}
    index_pfns = {pfn for f in files
                 if Path(f['path']).name == 'nodes.data' or Path(f['path']).suffix in ('.index', '.json')
                 for pfn in f['pfns']}
    pool_pfns = {pfn for f in pool_files for pfn in f['pfns']}
    pss = []
    for role, pid in [('qemu', vm.process.pid) for vm in vms] + [('backend', p) for p in backends] + [('controller', os.getpid())]:
        smaps = subprocess.check_output(['sudo', '-n', 'cat', f'/proc/{pid}/smaps_rollup'], text=True)
        values = {k: int(v.split()[0]) * 1024 for k, v in (line.split(':', 1) for line in smaps.splitlines() if ':' in line) if v.strip().endswith('kB')}
        pss.append(dict(role=role, pid=pid, **values))
    return dict(vm_count=len(vms), guest_file_resident_pages=[v['resident_pages'] for v in reports],
        file_mapping_unique_bytes=len(guest_pfns) * 4096,
        host_backing_cache_bytes=len(host_pfns) * 4096,
        host_index_cache_bytes=len(index_pfns) * 4096,
        pool_resident_bytes=len(pool_pfns) * 4096,
        pool_backing_overlap_bytes=len(pool_pfns & host_pfns) * 4096,
        mapping_backing_overlap_bytes=len(guest_pfns & host_pfns) * 4096,
        unique_cache_bytes=len(guest_pfns | host_pfns | pool_pfns) * 4096,
        process_pss_bytes=sum(v['Pss'] for v in pss),
        qemu_pss_bytes=sum(v['Pss'] for v in pss if v['role'] == 'qemu'),
        backend_pss_bytes=sum(v['Pss'] for v in pss if v['role'] == 'backend'),
        controller_pss_bytes=sum(v['Pss'] for v in pss if v['role'] == 'controller'),
        ksm_pages=sum(v.get('KSM', 0) for v in pss if v['role'] == 'qemu') // 4096,
        kpageflags_ksm_bit_pages=sum(p['ksm'] for vm in pages for p in vm['pages']),
        kpageflags_ksm_reliable=all(not vm['ksm_flag_negative_control']['ksm_bit'] for vm in pages),
        ksm_flag_negative_control=pages[0]['ksm_flag_negative_control'],
        first_vm_stream_reads=reports[0]['stream_reads'],
        transition=[v.get('transition') for v in reports],
        preparation=[v.get('preparation') for v in reports],
        guest_metadata_bytes=[v.get('metadata_bytes') for v in reports],
        bindings=[vm.qmp.execute('x-query-idax') for vm in vms] if pools else [],
        guest=reports, processes=pss, mapped_pages=pages, backing_files=files, pool_files=pool_files)


def copy_catalog(source, destination):
    """Give each writer its own index while sharing immutable layer inodes."""
    def copy_file(src, dst):
        if Path(src).parent.name == 'layers' and Path(src).suffix == '.data':
            os.link(src, dst)
            return dst
        return shutil.copy2(src, dst)
    shutil.copytree(source, destination, copy_function=copy_file)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, default=ROOT / 'results/current/memory')
    p.add_argument('--kernel', type=Path, default=ROOT / 'build/kernel-basic/arch/x86/boot/bzImage')
    p.add_argument('--service', type=Path, default=ROOT / 'target/release/idax-overlaybd')
    p.add_argument('--baseline', type=Path, default=ROOT / 'build/agentenv-durable-target/release/uvm-ublk-daemon')
    p.add_argument('--inplace-seal', action='store_true')
    p.add_argument('--systems', default='idax,overlaybd', help='serial system order')
    p.add_argument('--vms', type=int, choices=(1, 4), default=4)
    p.add_argument('--prepare-percent', type=int, choices=(0, 25, 50, 100))
    p.add_argument('--consume-percent', type=int, choices=(0, 25, 100), default=0)
    p.add_argument('--release-action', choices=('none', 'cancel', 'unmap', 'punch', 'truncate', 'pressure', 'host-pressure'), default='none')
    args = p.parse_args()
    systems = args.systems.split(',')
    if len(set(systems)) != len(systems) or not set(systems) <= {'idax', 'overlaybd'}:
        p.error('--systems must contain distinct idax and/or overlaybd')
    if args.prepare_percent is not None and (systems != ['idax'] or not args.inplace_seal or args.vms != 1):
        p.error('preparation probe requires --systems idax --inplace-seal --vms 1')
    private_bytes = (4 << 20) if args.prepare_percent is None else (64 << 20) * args.prepare_percent * args.consume_percent // 10000
    os.sched_setaffinity(0, set(range(34, 44, 2)))
    args.output.mkdir(parents=True, exist_ok=False)
    subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', str(ROOT / 'benchmarks/workloads/stream_read.c'),
                    '-o', str(ROOT / 'build/stream-read')], check=True)
    work = ROOT / 'runtime/runs' / f'memory-{time.time_ns()}'
    work.mkdir()
    tree = work / 'tree'
    tree.mkdir()
    with (tree / 'bench').open('xb') as stream:
        for _ in range(64):
            stream.write(b'Q' * (1 << 20))
    raw = work / 'base.ext4'
    with raw.open('xb') as stream:
        stream.truncate(256 << 20)
    subprocess.run(['mkfs.ext4', '-q', '-F', '-b', '4096', '-d', str(tree), str(raw)], check=True)
    subprocess.run([str(ROOT / 'target/release/idax-filesystem-fixture'), str(raw), str(work / 'normalized')], check=True)
    manifest = json.loads((work / 'normalized/manifest.json').read_text())
    subprocess.run([str(ROOT / 'target/release/comparison-overlaybd-fixture'), 'pack', str(raw), str(work / 'packed')], check=True)
    results = {}
    def save_progress(system, rows):
        pending = args.output / f'{system}-pages.pending'
        pending.write_bytes(gzip.compress(json.dumps(rows).encode(), mtime=0))
        pending.replace(args.output / f'{system}-pages.json.gz')
    with (ROOT / 'runtime/images/rootfs.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        for selected in systems:
            system = 'agentenv' if selected == 'overlaybd' else selected
            vms, backends, reports, rows, pools, bindings, sealed = [], [], [], [], [], [], []
            inplace = args.inplace_seal and system == 'idax'
            lower = [Path(e['path']) for e in manifest['extents']] if system == 'idax' else [work / 'packed/base.data']
            # Remove fixture-creation residency before each system reads its own backing.
            for path in set(lower):
                with path.open('rb') as source:
                    os.fsync(source.fileno())
                    os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            try:
                for child in range(args.vms):
                    directory = work / system / str(child)
                    directory.mkdir(parents=True)
                    a9.save(directory / 'config.json', dict(system=system, child=child, inplace_seal=inplace,
                        baseline_seal=args.inplace_seal and system == 'agentenv',
                        prepare_percent=args.prepare_percent, consume_percent=args.consume_percent,
                        private_bytes=private_bytes, release_action=args.release_action))
                    script = (ROOT / 'benchmarks/guest/guest_init.sh').read_text().replace('benchmarks/guest/guest.py', 'benchmarks/guest/memory_guest.py')
                    (directory / 'init.sh').write_text(script)
                    backend = (OverlayService(args.service.resolve(), directory / 'overlay', manifest['length'])
                        if system == 'idax' else OverlayBD(directory, raw, packed=work / 'packed', binary=args.baseline.resolve()))
                    backends.append(backend)
                    vm = a9.VM(directory, 'basic', a9.initrd(directory, 'CMP', str((directory / 'init.sh').relative_to(ROOT))),
                        suite='CMP', drives=[backend.drive if system == 'idax' else backend.device],
                        kernel_path=args.kernel.resolve(), drive_cache='none',
                        extra_args=['-machine', 'mem-merge=off', '-m', '768' if inplace else '1024'])
                    vms.append(vm)
                    for cpu in vm.qmp.execute('query-cpus-fast'):
                        os.sched_setaffinity(cpu['thread-id'], {2 + 2 * (child * 4 + cpu['cpu-index'])})
                    assert vm.qmp.execute('qom-get', {'path':'/machine', 'property':'mem-merge'}) is False
                    if system == 'idax':
                        a9.save(directory / 'table1.json', vm.manager.publish(manifest))
                    if inplace:
                        pool = Pool(manifest['length'])
                        pools.append(pool)
                        bindings.append(pool.bind(vm.qmp, writable=True))
                        a9.save(directory / 'pool1.json', bindings[-1])
                    vm.qmp.execute('cont')
                    reports.append(report(vm, 'MEMORY_SHARED'))
                    if child in (0, 3):
                        pids = [b.process.pid if system == 'idax' else daemon_pid(b.process.pid, 'uvm-ublk-daemon') for b in backends]
                        backing = lower + [vm.work / ('overlay' if system == 'idax' else 'active') for vm in vms]
                        if system == 'idax':
                            backing += [Path(manifest['catalog'])] + [vm.work / 'catalog' for vm in vms]
                        row = observed(work, vms, reports, backing, pids, pools)
                        row['stage'] = 'shared'
                        assert row['file_mapping_unique_bytes'] == (64 << 20) * (1 if system == 'idax' else child+1)
                        assert row['ksm_pages'] == 0, row['ksm_pages']
                        if row['kpageflags_ksm_reliable']:
                            assert row['kpageflags_ksm_bit_pages'] == 0
                        row['shared_identity_verified'] = True
                        rows.append(row)
                        save_progress(system, rows)
                        print(system, 'shared', child + 1, row['unique_cache_bytes'], flush=True)
                if args.prepare_percent is not None:
                    vm = vms[0]
                    a9.save(vm.work / 'prepare.json', {})
                    request = report(vm, 'MEMORY_RANGES')
                    prepared = pools[0].prepare(vm.qmp, bindings[0], request['ranges'], huge=True) if request['ranges'] else dict(batches=[])
                    a9.save(vm.work / 'pool-prepared.json', prepared)
                    reports = [report(vm, 'MEMORY_POOL_READY')]
                    row = observed(work, vms, reports, backing, pids, pools)
                    row['stage'] = 'pool-prepared'
                    row['host_preparation'] = prepared
                    rows.append(row)
                    save_progress(system, rows)
                for vm in vms:
                    a9.save(vm.work / 'cow.json', {})
                reports = [report(vm, 'MEMORY_PRIVATE') for vm in vms]
                row = observed(work, vms, reports, backing, pids, pools)
                row['stage'] = 'private-4m-per-vm' if args.prepare_percent is None else 'pool-consumed'
                rows.append(row)
                save_progress(system, rows)
                if args.prepare_percent is not None:
                    host_reclaim = reclaim_probe() if args.release_action == 'host-pressure' else None
                    a9.save(vms[0].work / 'release.json', {})
                    reports = [report(vms[0], 'MEMORY_POOL_RELEASED')]
                    row = observed(work, vms, reports, backing, pids, pools)
                    row['stage'] = 'release-' + args.release_action
                    if host_reclaim:
                        row['host_reclaim'] = host_reclaim
                    rows.append(row)
                    save_progress(system, rows)
                if inplace:
                    reports = []
                    for vm, backend, pool, binding in zip(vms, backends, list(pools), bindings):
                        catalog = vm.work / 'catalog'
                        copy_catalog(manifest['catalog'], catalog)
                        assert all(os.path.samefile(path, Path(manifest['catalog']) / 'layers' / path.name)
                                   for path in (catalog / 'layers').glob('*.data'))
                        controller = OverlayCheckpoint(vm.work / 'checkpoint', vm.qmp, catalog,
                            ROOT / 'target/release/idax-control', vm.process.pid, backend)
                        controller.preload('view1')
                        stage = StagedUpper(backend, budget=0)
                        try:
                            a9.save(vm.work / 'seal.json', {})
                            prep = report(vm, 'MEMORY_PREPARED')
                            status = stage.finalize()
                            handoff = controller.prepare_handoff(status, 2)
                            txn = controller.begin_staged(2, 'view1', status, prep['count'], handoff)
                            a9.save(vm.work / 'reserved.json', controller.stage_frame(handoff))
                            report(vm, 'MEMORY_DETACHED')
                            pool.seal(vm.qmp, binding)
                            delta = controller.commit(txn)
                            sealed.append(Path(status['path']))
                            pool.release_writeback_cache(status['path'])
                            controller.activate_next(txn)
                            next_pool = Pool(manifest['length'])
                            pools.append(next_pool)
                            a9.save(vm.work / 'install.json', dict(delta, next_pool=next_pool.bind(vm.qmp, writable=True)))
                            reports.append(report(vm, 'MEMORY_SEALED'))
                            controller.finish(2)
                        finally:
                            stage.close()
                    pids += [worker.process.pid for backend in backends for worker in backend.storage_workers.values()]
                    row = observed(work, vms, reports, backing, pids, pools)
                    row['stage'] = 'sealed-4m-per-vm' if args.prepare_percent is None else 'pool-sealed'
                    rows.append(row)
                    save_progress(system, rows)
                    for vm in vms:
                        a9.save(vm.work / 'next.json', {})
                    reports = [report(vm, 'MEMORY_NEXT') for vm in vms]
                    row = observed(work, vms, reports, backing, pids, pools)
                    row['stage'] = 'next-4m-per-vm' if args.prepare_percent is None else 'pool-next'
                    rows.append(row)
                    save_progress(system, rows)
                elif args.inplace_seal:
                    reports = []
                    for vm, backend in zip(vms, backends):
                        a9.save(vm.work / 'seal.json', {})
                        report(vm, 'MEMORY_PREPARED')
                        backend.checkpoint(2)
                        layer = vm.work / 'sealed-2.data'
                        sealed.append(layer)
                        a9.save(vm.work / 'snapshot-2.json', dict(lowers=[str(work / 'packed/base.data'), str(layer)]))
                        for path in (layer, vm.work / 'snapshot-2.json', vm.work / 'active/upper.data',
                                     vm.work / 'active/upper.index', vm.work / 'active', vm.work):
                            descriptor = os.open(path, os.O_RDONLY)
                            try:
                                os.fsync(descriptor)
                            finally:
                                os.close(descriptor)
                        a9.save(vm.work / 'install.json', {})
                        reports.append(report(vm, 'MEMORY_SEALED'))
                    backing += sealed + [vm.work / 'snapshot-2.json' for vm in vms]
                    row = observed(work, vms, reports, backing, pids, pools)
                    row['stage'] = 'sealed-4m-per-vm'
                    rows.append(row)
                    save_progress(system, rows)
                    for vm in vms:
                        a9.save(vm.work / 'next.json', {})
                    reports = [report(vm, 'MEMORY_NEXT') for vm in vms]
                    row = observed(work, vms, reports, backing, pids, pools)
                    row['stage'] = 'next-4m-per-vm'
                    rows.append(row)
                    save_progress(system, rows)
                for vm in vms:
                    a9.save(vm.work / 'done.json', {})
                for vm in vms:
                    vm.wait('CMP_GUEST_PASS')
                    vm.process.wait(timeout=30)
                    vm.reader.join(timeout=5)
                    assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:', vm.log.read_text())
                for child, layer in enumerate(sealed):
                    # Verify the durable P version after each producer has written Q.
                    snapshot = work / f'verified-{child}.ext4'
                    payload = work / f'verified-{child}.payload'
                    base = work / ('normalized/base/upper.data' if system == 'idax' else 'packed/base.data')
                    subprocess.run([str(ROOT / 'target/release/comparison-overlaybd-fixture'), 'unpack',
                        str(snapshot), str(base), str(layer)], check=True)
                    subprocess.run(['e2fsck', '-fn', str(snapshot)], check=True, capture_output=True)
                    subprocess.run(['debugfs', '-R', f'dump /bench {payload}', str(snapshot)], check=True, capture_output=True)
                    expected = bytes([65 + child]) * private_bytes
                    if args.release_action != 'truncate':
                        expected += (b'\0' if args.release_action == 'punch' else b'Q') * ((64 << 20) - private_bytes)
                    assert payload.read_bytes() == expected
                    payload.unlink()
                    snapshot.unlink()
                results[system] = rows
            finally:
                for child, vm in enumerate(vms):
                    vm.close()
                    shutil.copy2(vm.log, args.output / f'{system}-{child}.log')
                for backend in backends:
                    backend.close()
                for pool in pools:
                    pool.close()
    (args.output / 'pages.json.gz').write_bytes(gzip.compress(json.dumps(results).encode(), mtime=0))
    summary = dict(result='PASS', work=str(work), dataset_bytes=64 << 20, private_bytes_per_vm=private_bytes,
        prepare_percent=args.prepare_percent, consume_percent=args.consume_percent, release_action=args.release_action,
        vcpus_per_vm=4, ram_mib_per_vm={'idax':768 if args.inplace_seal else 1024, 'agentenv':1024},
        inplace_seal=args.inplace_seal, qemu_mem_merge=False, system_order=systems,
        host_ksm_run=Path('/sys/kernel/mm/ksm/run').read_text().strip(),
        index_cache_included=True, catalog_immutable_hardlinks=True,
        independently_verified_snapshots=args.vms * len(systems) if args.inplace_seal else 0,
        vcpu_host_cpus=list(range(2, 2 + args.vms*8, 2)), other_host_cpus=list(range(34, 44, 2)),
        artifacts={str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (args.kernel, args.service, args.baseline)},
        systems={k: [{a: b for a, b in row.items() if a not in ('guest', 'processes', 'mapped_pages', 'backing_files', 'pool_files')}
                     for row in rows] for k, rows in results.items()})
    a9.save(args.output / 'summary.json', summary)
    print(json.dumps(summary), flush=True)


if __name__ == '__main__':
    host_reclaim = '--release-action' in sys.argv and sys.argv[sys.argv.index('--release-action')+1] == 'host-pressure'
    with ksm_disabled(), (isolated_reclaim_group() if host_reclaim else nullcontext()):
        main()
