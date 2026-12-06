#!/usr/bin/env python3
"""Paired native P1 IO and restart checks, with owned runtime cleanup."""
import argparse
import csv
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path[:0] = [str(ROOT / 'benchmarks/support'), str(ROOT / 'tests/guest/shared')]
from baseline import OverlayBD
from control_channel import host_channel
from metrics import daemon_pid
spec = importlib.util.spec_from_file_location('native_vm', ROOT / 'tests/guest/shared/run.py')
vm_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm_module)
CASES = [('read', 4096, 10000, 1, 0, 0), ('write', 4096, 10000, 1, 16, 1),
         ('write', 262144, 256, 4, 16, 1)]


def run(*args, **kw):
    return subprocess.run(list(map(str, args)), check=True, **kw)


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')


def cpu(pid):
    fields = Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK')


def pss(pid):
    data = run('sudo', '-n', 'cat', f'/proc/{pid}/smaps_rollup', capture_output=True, text=True).stdout
    return int(next(line.split()[1] for line in data.splitlines() if line.startswith('Pss:')))


class Native:
    def __init__(self, directory, packed, queues=1, reopen=False, snapshot=None, image_bytes=1<<30, binary=None, cpu_affinity=None, direct_io=False, block_index=True):
        started=time.perf_counter_ns()
        self.directory = directory
        base_stat=(packed/'base.data').stat()
        self.base_identity=base_stat.st_dev,base_stat.st_ino
        binary = binary or ROOT / 'target/release/idax-overlaybd'
        scripts=os.environ.get('IDAX_GUEST_SCRIPTS')
        features_path=(Path(scripts).parents[1] if scripts else ROOT)/'linux/qemu/lightweight-features.json'
        features=json.loads(features_path.read_text()) if features_path.exists() else {}
        if not reopen:
            saved = json.loads(Path(snapshot).read_text()) if snapshot else {}
            root = saved.get('nativeIndex')
            if not snapshot and block_index and features.get('block_index'):
                root = Path(os.environ.get('IDAX_BLOCK_ROOT',packed.parent/'base.block.json'))
                if not root.is_file():raise ValueError('offline block root is missing: '+str(root))
            lowers = ['--block-root',root] if root else [p['file'] for p in saved['lowers']] if snapshot else [packed/'base.data']
            run(binary, 'native-init-hybrid' if features.get('hybrid_upper') else 'native-init', directory, image_bytes, *lowers)
        if direct_io:
            config = directory/'global.json'
            value = json.loads(config.read_text()); value['ioEngine'] = 2
            config.write_text(json.dumps(value))
        initialized=time.perf_counter_ns()
        self.log = (directory / 'service.log').open('a')
        self.resident_reads=features.get('resident_reads',False)
        self.process = subprocess.Popen(['sudo', '-n', 'env',
            'IDAX_RESIDENT_READS='+('1' if self.resident_reads else '0'),
            'taskset', '-c', ','.join(map(str,cpu_affinity or [10,12])), str(binary), 'native-serve', str(directory), str(queues)],
            stdout=self.log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 30
            while not (directory / 'ublk.json').exists():
                if self.process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError((directory / 'service.log').read_text())
                time.sleep(.05)
            record = json.loads((directory / 'ublk.json').read_text())
            self.device = Path(record['device'])
            self.pid = daemon_pid(self.process.pid, 'idax-overlaybd')
            ready=time.perf_counter_ns()
            run('sudo', '-n', 'chown', os.getuid(), self.device, directory / 'control.sock')
            self.block_gc = None
            if json.loads((directory/'image.json').read_text()).get('nativeIndex'):
                from native_block_gc import POOL
                self.block_gc = POOL
                POOL.register(directory/'image.json')
            self.creation_profile=dict(initialize_ns=initialized-started,service_ns=ready-initialized,
                ownership_ns=time.perf_counter_ns()-ready,total_ns=time.perf_counter_ns()-started)
        except Exception:
            self.close()
            raise

    def call(self, operation, **arguments):
        previous = json.loads((self.directory/'image.json').read_text()).get('upper',{}) if operation=='checkpoint' else None
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(30)
            sock.connect(str(self.directory / 'control.sock'))
            sock.sendall((json.dumps(dict(operation=operation, **arguments)) + '\n').encode())
            result = json.loads(sock.makefile('r').readline())
            if 'error' in result:
                raise RuntimeError(result)
            if operation=='checkpoint' and getattr(self,'block_gc',None):
                self.block_gc.published(self.directory/'image.json',result['snapshot_config'],previous)
            return result

    def close(self):
        try:
            if self.process.poll() is None:
                try:
                    self.call('shutdown')
                    self.process.wait(timeout=30)
                finally:
                    if self.process.poll() is None:
                        pid = getattr(self, 'pid', daemon_pid(self.process.pid, 'idax-overlaybd'))
                        run('sudo', '-n', 'kill', '-TERM', pid)
                        self.process.wait(timeout=30)
        finally:
            record = self.directory / 'ublk.json'
            if record.exists():
                run('sudo', '-n', ROOT / 'target/release/idax-overlaybd', 'native-remove',
                    json.loads(record.read_text())['id'])
                record.unlink()
            self.log.close()
            if getattr(self,'block_gc',None):self.block_gc.close(self.directory/'image.json')


class Guest:
    def __init__(self, work, device, *, profile='basic', script='native_guest.py', shared_device=False, reporting=False,
                 deferred=False, root_snapshot=None, external_sources=False, reporting_order=9,
                 io_threads=0, mount_options='noatime', expedited_rcu=False, disable_thp=False,
                 qemu_path=None, kernel_path=None, mapping_enabled=True, file_thp=False, aperture_bytes=None, vcpu_cpus=None, control_cpus=None,
                 prefault_fd=None):
        creation_started=time.perf_counter_ns()
        self.mapping_enabled = mapping_enabled
        self.prefault_fd = qemu_path is None if prefault_fd is None else prefault_fd
        work.mkdir()
        init = (ROOT / 'benchmarks/guest/guest_init.sh').read_text().replace(
            'benchmarks/guest/guest.py', f'performance/scripts/{script}')
        import shlex
        init = init.replace('#!/bin/bash', '#!/bin/bash\nexport IDAX_NATIVE_MOUNT=' + shlex.quote(mount_options), 1)
        init = init.replace('#!/bin/bash', '#!/bin/bash\nexport PYTHONPATH=/host/benchmarks/support/implementation_bootstrap', 1)
        guest_scripts = os.environ.get('IDAX_GUEST_SCRIPTS')
        features_path=(Path(guest_scripts).parents[1]/'linux/qemu/lightweight-features.json'
                       if guest_scripts else ROOT/'linux/qemu/lightweight-features.json')
        self.lightweight_features=(json.loads(features_path.read_text())
                                   if shared_device and features_path.exists() else {})
        compact_windows=self.lightweight_features.get('compact_windows',False)
        short_read=self.lightweight_features.get('short_read',False)
        if guest_scripts:
            selected_scripts = '/host/' + str(Path(guest_scripts).relative_to(ROOT))
            selected_root = selected_scripts.rsplit('/performance/scripts', 1)[0]
            source_scripts = '/host-selected/performance/scripts'
            init = init.replace('/host/performance/scripts/' + script, source_scripts + '/' + script)
            setup = ('mkdir -p /host-selected\nmount --bind ' + shlex.quote(selected_root) +
                     ' /host-selected\n')
            init = init.replace('python3 ' + source_scripts + '/' + script,
                                setup + 'python3 ' + source_scripts + '/' + script)
            init = init.replace('#!/bin/bash', '#!/bin/bash\nexport IDAX_GUEST_SCRIPTS=' + shlex.quote(source_scripts), 1)
        if external_sources:
            source = (source_scripts if guest_scripts else '/host/performance/scripts') + '/' + script
            local = '/run/native_checkpoint_guest.py'
            body = f'python3 {local}; if [[ $? == 0 ]]; then echo CMP_GUEST_PASS; else echo CMP_GUEST_FAIL; fi; sync; /bin/busybox poweroff -f'
            init = init.replace('python3 ' + source,
                f'cp {source} {local}\nexec /bin/bash -c ' + shlex.quote(body))
        (work / 'init.sh').write_text(init)
        self.vm = vm_module.VM.__new__(vm_module.VM)
        self.channel = None
        try:
            affinity=os.sched_getaffinity(0)
            os.sched_setaffinity(0, control_cpus or {14,16})
            old_thp = None
            try:
                if disable_thp:
                    import ctypes
                    libc = ctypes.CDLL(None,use_errno=True)
                    old_thp = libc.prctl(42,0,0,0,0)  # PR_GET_THP_DISABLE
                    if old_thp < 0 or libc.prctl(41,1,0,0,0):
                        raise OSError(ctypes.get_errno(),'disable QEMU THP')
                ramdisk_started=time.perf_counter_ns()
                ramdisk=vm_module.initrd(work, 'CMP', str((work/'init.sh').relative_to(ROOT)))
                vm_started=time.perf_counter_ns()
                self.vm.__init__(work, profile, ramdisk,
                suite='CMP', drives=[device], drive_cache='none', idax_device=shared_device, root_snapshot=root_snapshot,
                qemu_path=qemu_path, kernel_path=kernel_path,aperture_bytes=aperture_bytes or vm_module.CAPACITY,
                kernel_append='i8042.nokbd i8042.noaux idax.lazy_memmap=1' +
                    (' native_cache.compact_windows=1' if compact_windows else '') +
                    (' native_cache.short_read=1' if short_read else '') +
                    (' native_cache.tail_read=1' if self.lightweight_features.get('tail_read') else '') +
                    (' native_cache.tail_small_files=1' if self.lightweight_features.get('tail_small_files') else '') +
                    (' native_cache.tail_read_only=1' if self.lightweight_features.get('tail_read_only') else '') +
                    (' native_cache.tail_exec_fallback=1' if self.lightweight_features.get('tail_exec_fallback') else '') +
                    (' native_cache.exec_bounded_hints=1' if self.lightweight_features.get('exec_bounded_hints') else '') +
                    (f' page_reporting.page_reporting_order={reporting_order}' if reporting else '') +
                    (' rcupdate.rcu_expedited=1' if expedited_rcu else ''), extra_args=[
                    *(['-msg','timestamp=on'] if os.environ.get('IDAX_QMP_TRACE')=='1' else []),
                    *(['-incoming', 'defer'] if deferred else []),
                    *(['-global', 'incremental-dax.external-sources=on'] if external_sources else []),
                    *(['-global', 'incremental-dax.compact-windows=on'] if compact_windows else []),
                    *(['-global', 'incremental-dax.prefault-profile=on'] if self.lightweight_features.get('prefault_profile') else []),
                    *(['-global', 'incremental-dax.window-eager-prefault=off'] if self.lightweight_features.get('window_eager_prefault') is False else []),
                    *(['-global', 'incremental-dax.retained-hints=on'] if self.lightweight_features.get('retained_hints') else []),
                    *(['-global', 'incremental-dax.restore-hints=on'] if self.lightweight_features.get('restore_hints') else []),
                    *(['-global', 'incremental-dax.hint-prefault=on'] if self.lightweight_features.get('hint_prefault') else []),
                    *(['-global', 'incremental-dax.hint-prefault-limit='+str(self.lightweight_features['hint_prefault_limit'])]
                      if self.lightweight_features.get('hint_prefault') and 'hint_prefault_limit' in self.lightweight_features else []),
                    *(['-machine', 'sata=off'] if self.lightweight_features.get('omit_unused_sata') else []),
                    *(['-global', 'incremental-dax.file-thp=on'] if file_thp else []),
                    *(['-object', f'main-loop,id=mainloop,thread-pool-max={io_threads}'] if io_threads else []),
                    *(['-object', 'iothread,id=reporter', '-device',
                       'virtio-balloon-pci,free-page-reporting=on,free-page-hint=on,iothread=reporter'] if reporting else []),
                    '-machine', 'mem-merge=off', '-m', '3072', '-smp', str(len(vcpu_cpus) if vcpu_cpus else 4),
                    '-device', 'virtio-serial-pci', '-chardev',
                    f'socket,id=bench,path={work / "control.sock"},server=on,wait=off',
                    '-device', 'virtserialport,chardev=bench,name=idax-bench'])
                vm_finished=time.perf_counter_ns()
                if compact_windows and self.vm.manager:
                    self.vm.manager.capacity-=1<<30
            finally:
                try:
                    if old_thp is not None and old_thp >= 0:
                        if libc.prctl(41,old_thp,0,0,0):
                            raise OSError(ctypes.get_errno(),'restore controller THP policy')
                finally:
                    os.sched_setaffinity(0, affinity)
            for item in self.vm.qmp.execute('query-cpus-fast'):
                os.sched_setaffinity(item['thread-id'], {vcpu_cpus[item['cpu-index']] if vcpu_cpus else 2 + 2 * item['cpu-index']})
            if os.environ.get('IDAX_QMP_TRACE')=='1':
                for event in ('handle_qmp_command','monitor_qmp_in_band_enqueue','monitor_qmp_in_band_dequeue',
                              'monitor_qmp_cmd_in_band','monitor_qmp_respond'):
                    self.vm.qmp.execute('trace-event-set-state',dict(name=event,enable=True))
            if disable_thp:
                status = Path(f'/proc/{self.vm.process.pid}/status').read_text()
                assert any(line.split(':',1)[1].strip() == '0' for line in status.splitlines()
                    if line.startswith('THP_enabled:')), 'QEMU THP remains enabled'
            self.channel = host_channel(work)
            self.creation_profile=dict(total_ns=time.perf_counter_ns()-creation_started,
                before_initrd_ns=ramdisk_started-creation_started,initrd_ns=vm_started-ramdisk_started,
                vm_ns=vm_finished-vm_started,control_ns=time.perf_counter_ns()-vm_finished,
                vm=getattr(self.vm,'creation_profile',{}))
            if not deferred:
                self.vm.qmp.execute('cont')
                self.ready = self.channel.receive('READY')
                if guest_scripts:
                    expected=source_scripts.rsplit('/performance/scripts',1)[0]+'/benchmarks/support'
                    if self.ready.get('selected_support')!=expected:
                        raise RuntimeError('guest support selection was not installed')
        except Exception:
            self.close()
            raise

    def call(self, operation, **kwargs):
        if operation in ('catalog-handoff','catalog-range-handoff') and getattr(self,'catalog_diagnostic',False):
            kwargs['checkpoint_diagnostic']=True
        started=time.perf_counter_ns()
        before=self.channel.metrics.copy()
        self.channel.send('COMMAND', dict(operation=operation, **kwargs))
        value=self.channel.receive('RESULT')
        if operation.startswith('catalog-'):
            self.last_catalog_control=dict(total_ns=time.perf_counter_ns()-started,
                **{k:v-before[k] for k,v in self.channel.metrics.items()})
            if isinstance(value,dict):value['_control']=self.last_catalog_control
        return value

    def call_binary(self, operation, payload):
        started=time.perf_counter_ns();before=self.channel.metrics.copy()
        self.channel.send('COMMAND',dict(operation=operation,binary_bytes=len(payload)))
        self.channel.send('CATALOG',payload)
        value=self.channel.receive('RESULT')
        self.last_catalog_control=dict(total_ns=time.perf_counter_ns()-started,
            **{k:v-before[k] for k,v in self.channel.metrics.items()})
        return value

    def close(self):
        if self.channel:
            self.channel.close()
        if hasattr(self.vm, 'process'):
            self.vm.close()


def prepare(work):
    raw = work / 'base.ext4'
    with raw.open('wb') as stream:
        stream.truncate(1 << 30)
    run('mkfs.ext4', '-q', '-F', '-b', '4096', '-E', 'lazy_itable_init=0,lazy_journal_init=0', raw)
    packed = work / 'packed'
    run(ROOT / 'target/release/comparison-overlaybd-fixture', 'pack', raw, packed)
    return raw, packed


def sample(work, output, raw, packed, system, pair, args):
    work.mkdir()
    backend = guest = None
    try:
        backend = Native(work / 'active', packed) if system == 'native' else OverlayBD(work, raw, packed=packed, binary=args.baseline, cpu_affinity=[10,12])
        pid = backend.pid if system == 'native' else daemon_pid(backend.process.pid, 'uvm-ublk-daemon')
        guest = Guest(work / 'vm', backend.device)
        guest.call('fill')
        rows = []
        for case in CASES:
            before = backend.call('metrics') if system == 'native' else None
            start_cpu = cpu(pid)
            row = guest.call('probe', arguments=case)
            row.update(pair=pair, system=system, arguments=case, backend_cpu_s=cpu(pid)-start_cpu,
                backend_pss_kib=pss(pid), controller_pss_kib=pss(os.getpid()))
            if before:
                after = backend.call('metrics')
                row['backend_delta'] = {k: after[k]-v for k,v in before.items()}
            rows.append(row)
        guest.call('stop')
        guest.vm.wait('CMP_GUEST_PASS')
        save(output / f'pair-{pair}-{system}.json', dict(guest=guest.ready, cases=rows))
        return rows
    except Exception:
        if guest:
            shutil.copy2(guest.vm.log, output / f'error-{pair}-{system}.log')
        raise
    finally:
        if guest:
            guest.close()
        if backend:
            backend.close()
        run('sudo', '-n', 'rm', '-rf', '--', work)


def semantics(work, output, packed):
    work.mkdir()
    rows = []
    backend = guest = None
    try:
        for step in range(1, 6):
            backend = Native(work / 'active', packed, queues=2, reopen=step > 1)
            guest = Guest(work / f'write-{step}', backend.device)
            if step > 1:
                guest.call('check', step=step-1)
            row = guest.call('sync', step=step)
            # No guest unmount and no native sync on shutdown: the completed
            # guest operation alone establishes the tested persistence boundary.
            guest.close()
            guest = None
            row['backend'] = backend.call('metrics')
            backend.close()
            backend = None
            rows.append(row)
        backend = Native(work / 'active', packed, queues=2, reopen=True)
        guest = Guest(work / 'verify', backend.device)
        rows.append(guest.call('check', step=5))
        guest.call('stop')
        guest.vm.wait('CMP_GUEST_PASS')
        save(output / 'sync-reopen.json', dict(queues=2, stages=rows, result='PASS'))
    except Exception:
        if guest:
            shutil.copy2(guest.vm.log, output / 'error-sync.log')
        raise
    finally:
        if guest:
            guest.close()
        if backend:
            backend.close()
        run('sudo', '-n', 'rm', '-rf', '--', work)


def report(rows):
    comparison = []
    for case in CASES:
        pairs = sorted({r['pair'] for r in rows})
        metrics = ['elapsed_ns', 'p99_ns'] + (['sync_ns', 'sync_p99_ns'] if case[0] == 'write' else [])
        item = dict(arguments=case, metrics={})
        for metric in metrics:
            ratios = []
            for pair in pairs:
                a = next(r for r in rows if r['pair']==pair and r['system']=='native' and tuple(r['arguments'])==case)
                b = next(r for r in rows if r['pair']==pair and r['system']=='overlaybd' and tuple(r['arguments'])==case)
                ratios.append(a[metric] / b[metric])
            limit = 1.10 if 'p99' in metric else 1.05
            item['metrics'][metric] = dict(ratios=ratios, median=statistics.median(ratios),
                minimum=min(ratios), maximum=max(ratios), limit=limit, passed=statistics.median(ratios)<=limit)
        comparison.append(item)
    return comparison


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--rounds', type=int, choices=[1,3,5], default=3)
    parser.add_argument('--skip-semantics', action='store_true')
    parser.add_argument('--semantics-only', action='store_true')
    parser.add_argument('--baseline', type=Path, required=True,
        help='daemon built with overlaybd/skip-layer-digest and the FLUSH fixture patch')
    args = parser.parse_args()
    if args.semantics_only and args.skip_semantics:
        parser.error("--semantics-only conflicts with --skip-semantics")
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    work = Path(tempfile.mkdtemp(prefix='native-e1-', dir=ROOT / 'runtime'))
    ksm = Path('/sys/kernel/mm/ksm/run').read_text().strip()
    rows = []
    try:
        run('sudo', '-n', 'tee', '/sys/kernel/mm/ksm/run', input='0\n', text=True, stdout=subprocess.DEVNULL)
        save(args.output / 'config.json', dict(label='native-p1-e1', mode='semantics-only' if args.semantics_only else 'paired', kernel='basic', build='release',
            vcpus=4, ram_mib=3072, filesystem_mib=1024, vcpu_host_cpus=[2,4,6,8], backend_host_cpus=[10,12],
            qemu_emulator_host_cpus=[14,16], probe_guest_cpus=[0,1,2,3],
            ublk_queues=1, ublk_depth=16, ublk_buffer_bytes=262144, buffer_budget_mib=4,
            ksm=False, drive_cache='none', cases=CASES, working_set_mib=256,
            completion='IO with periodic and final fsync; byte comparison outside timing',
            native_index='LogStructured', layer_digest=False, premerged_index_cache=False,
            host_kernel=os.uname().release, cpu_model=next(s.split(':',1)[1].strip() for s in Path('/proc/cpuinfo').read_text().splitlines() if s.startswith('model name')),
            governor=Path('/sys/devices/system/cpu/cpu2/cpufreq/scaling_governor').read_text().strip(),
            baseline=str(args.baseline)))
        raw, packed = prepare(work)
        total = 0 if args.semantics_only else args.rounds
        pair = 1
        while pair <= total:
            for system in (['native','overlaybd'] if pair % 2 else ['overlaybd','native']):
                rows.extend(sample(work / f'{pair}-{system}', args.output, raw, packed, system, pair, args))
                print(f'pair {pair} {system} complete', flush=True)
            comparison = report(rows)
            save(args.output / 'comparison.json', comparison)
            if pair == 3 and total == 3 and any(any(v>m['limit'] for v in m['ratios']) for c in comparison for m in c['metrics'].values()):
                total = 5
            pair += 1
        fields = ['pair','system','arguments','elapsed_ns','cpu_us','p99_ns','sync_calls','sync_ns',
                  'sync_p99_ns','backend_cpu_s','backend_pss_kib','controller_pss_kib']
        with (args.output / 'samples.csv').open('w') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore', lineterminator='\n')
            writer.writeheader()
            writer.writerows(rows)
        if not args.skip_semantics:
            semantics(work / 'semantics', args.output, packed)
    finally:
        run('sudo', '-n', 'rm', '-rf', '--', work)
        run('sudo', '-n', 'tee', '/sys/kernel/mm/ksm/run', input=ksm+'\n', text=True, stdout=subprocess.DEVNULL)
        save(args.output / 'cleanup.json', dict(runtime_removed=not work.exists(), ksm_restored=ksm))


if __name__ == '__main__':
    main()
