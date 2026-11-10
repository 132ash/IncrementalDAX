"""Current IDAX and OverlayBD sessions using the same guest and source image."""
from concurrent.futures import ThreadPoolExecutor
import json
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from workloads import ROOT
from cleanup import save

sys.path.insert(0, str(ROOT / 'benchmarks/support'))
sys.path.insert(0, str(ROOT / 'linux/qemu'))
sys.path.insert(0, str(ROOT / 'tests/guest/shared'))
runner_spec = importlib.util.spec_from_file_location('agent_vm_runner', ROOT / 'tests/guest/shared/run.py')
a9 = importlib.util.module_from_spec(runner_spec)
runner_spec.loader.exec_module(a9)
from baseline import OverlayBD
from control_channel import host_channel
from image import create_branch
from metrics import daemon_pid
from memory_checkpoint import MemoryCheckpoint
from overlaybd import OverlayService
from pool import Pool


def execute(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def parallel(sessions, function):
    with ThreadPoolExecutor(max_workers=len(sessions)) as executor:
        return list(executor.map(function, sessions))


class Session:
    def __init__(self, work, inputs, system, worker, args):
        self.work, self.inputs, self.system, self.worker, self.args = work, inputs, system, worker, args
        self.vm = self.backend = self.channel = None
        self.pools, self.retained, self.layers = [], [], []
        self.base = 'view1'
        self.work.mkdir()
        self.spec = json.loads((inputs / 'workload.json').read_text())
        self.normalized = (json.loads((inputs / 'normalized/manifest.json').read_text())
            if system == 'idax' else dict(length=self.spec['filesystem_bytes']))
        self.catalog = None

    def start(self):
        started = time.perf_counter_ns()
        if self.system == 'idax':
            branch = create_branch(self.normalized['catalog'], self.work / 'catalog', self.args.binaries / 'idax-control')
            self.catalog = Path(branch['catalog'])
            self.backend = OverlayService(self.args.binaries / 'idax-overlaybd', self.work / 'overlay', self.normalized['length'])
            drive = self.backend.drive
        else:
            self.backend = OverlayBD(self.work, self.inputs / 'base.ext4', packed=self.inputs / 'packed', binary=self.args.baseline)
            drive = self.backend.device
        save(self.work / 'config.json', dict(system=self.system, worker=self.worker,
            inputs='/host/' + str(self.inputs.relative_to(ROOT))))
        init = (ROOT / 'benchmarks/guest/guest_init.sh').read_text().replace(
            'benchmarks/guest/guest.py', 'performance/scripts/guest.py')
        (self.work / 'init.sh').write_text(init)
        # Keep ownership of a partially initialized VM for exception cleanup.
        self.vm = a9.VM.__new__(a9.VM)
        self.vm.__init__(self.work, 'basic', a9.initrd(self.work, 'CMP', str((self.work / 'init.sh').relative_to(ROOT))),
            suite='CMP', drives=[drive], drive_cache='none', kernel_path=self.args.kernel,
            kernel_append='i8042.nokbd i8042.noaux', extra_args=[
                '-machine', 'mem-merge=off', '-m', '3072', '-smp', '4',
                '-device', 'virtio-serial-pci', '-chardev',
                f'socket,id=bench,path={self.work / "control.sock"},server=on,wait=off',
                '-device', 'virtserialport,chardev=bench,name=idax-bench'])
        for cpu in self.vm.qmp.execute('query-cpus-fast'):
            os.sched_setaffinity(cpu['thread-id'], {2 + 2 * (self.worker * 4 + cpu['cpu-index'])})
        self.channel = host_channel(self.work)
        initial_prepare = pool_ms = 0
        if self.system == 'idax':
            table = self.vm.manager.publish(dict(self.normalized, catalog=str(self.catalog)))
            save(self.work / 'table.json', table)
            self.pool, self.binding, pool_ms = self.new_pool()
            save(self.work / 'pool.json', self.binding)
            self.controller = MemoryCheckpoint(self.work / 'checkpoint', self.backend,
                self.catalog, self.args.binaries / 'idax-control')
            initial_prepare = self.controller.prepare(self.base, table=table)['total_ms']
        self.vm.qmp.execute('cont')
        ready = self.channel.receive('READY')
        return dict(instance_start_ms=(time.perf_counter_ns() - started) / 1e6,
            initial_checkpoint_prepare_ms=initial_prepare, pool_create_bind_ms=pool_ms, guest=ready)

    def new_pool(self):
        start = time.perf_counter_ns()
        pool = Pool(self.normalized['length'], preserve_ept=False)
        self.pools.append(pool)
        binding = pool.bind(self.vm.qmp, writable=True)
        return pool, binding, (time.perf_counter_ns() - start) / 1e6

    def prepare_next(self):
        if self.system == 'idax':
            return self.controller.prepare(self.base)['total_ms']
        return 0

    def checkpoint(self, generation):
        started = time.perf_counter_ns()
        self.channel.send('CUT', {})
        prepared = self.channel.receive('PREPARED')
        if self.system == 'idax':
            frame = self.controller.stage_frame(self.binding, prepared['pages'])
            self.channel.send('RESERVED', frame)
            self.channel.receive('DETACHED')
            self.pool.seal(self.vm.qmp, self.binding)
            ack = self.controller.publish(generation, self.base, self.pool, self.binding,
                prepared['pages'], prepared['dirty'])
            self.retained.append(Path(ack['pool']))
            self.pool, self.binding, pool_ms = self.new_pool()
            self.channel.send('INSTALL', dict(next_pool=self.binding))
            resumed = self.channel.receive('RESUMED')
            durable = self.controller.wait_durable(ack['request_id'])
            durable_ms = (time.perf_counter_ns() - started) / 1e6
            self.base = f'memory-{generation}'
        else:
            self.backend.checkpoint(generation)
            self.layers.append(self.work / f'sealed-{generation}.data')
            snapshot = self.work / f'snapshot-{generation}.json'
            save(snapshot, dict(lowers=[str(self.inputs / 'packed/base.data'), *map(str, self.layers)]))
            for path in (snapshot, self.layers[-1], self.work / 'active/upper.data',
                         self.work / 'active/upper.index', self.work / 'active', self.work):
                fd = os.open(path, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            durable_ms = (time.perf_counter_ns() - started) / 1e6
            durable, pool_ms = dict(generation=generation), 0
            self.channel.send('INSTALL', {})
            resumed = self.channel.receive('RESUMED')
        self.channel.send('DURABLE', durable)
        revisit = self.channel.receive('REVISIT')
        completed = self.channel.receive('COMPLETED')
        return dict(generation=generation, pause_ms=resumed['pause_ms'],
            request_to_durable_ms=durable_ms,
            request_to_completed_ms=(time.perf_counter_ns() - started) / 1e6,
            prepare_ms=prepared['prepare_ms'], next_pool_ms=pool_ms,
            revisit_ms=revisit['command_ms'], completed=completed)

    def verify_live(self):
        self.channel.send('VERIFY', {})
        return self.channel.receive('FINISHED')

    def backing(self):
        roots = [self.work / 'overlay', self.catalog] if self.system == 'idax' else [self.work / 'active']
        paths = {Path(e['path']) for e in self.normalized['extents']} if self.system == 'idax' else {self.inputs / 'packed/base.data'}
        for root in roots:
            paths.update(p for p in root.rglob('*') if p.is_file() and p.suffix in ('.data', '.index', '.json'))
        paths.update(self.pools[i].path for i in range(len(self.pools)))
        paths.update(self.layers)
        if self.system == 'idax':
            paths.update((self.work / 'checkpoint').glob('*.json'))
        else:
            paths.update(self.work.glob('snapshot-*.json'))
        paths.update(self.work.glob('*.json'))
        return paths

    def stop_guest(self):
        self.channel.send('STOP', {})
        self.channel.receive('DRAINED')
        self.vm.wait('CMP_GUEST_PASS')
        self.vm.process.wait(timeout=30)
        if self.vm.process.returncode:
            raise RuntimeError('QEMU exited unsuccessfully')
        if re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:', self.vm.log.read_text()):
            raise RuntimeError('guest kernel reported an error')

    def close(self):
        errors = []
        actions = []
        # Publication may retain a pool before its final acknowledgement returns.
        for path in (self.work / 'checkpoint').glob('memory-*.json'):
            try:
                record = json.loads(path.read_text())
                if record.get('pool'):
                    retained = Path(record['pool'])
                    if retained.parent != Path('/dev/shm') or not retained.name.startswith('idax-memory-'):
                        raise ValueError('unexpected retained-pool path')
                    if retained not in self.retained:
                        self.retained.append(retained)
            except Exception as error:
                errors.append(str(error))
        if self.vm and hasattr(self.vm, 'process'):
            def stop_vm():
                if self.vm.process.poll() is None:
                    self.vm.process.terminate()
                    try:
                        self.vm.process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        self.vm.process.kill()
                        self.vm.process.wait(timeout=10)
                if hasattr(self.vm, 'reader'):
                    self.vm.reader.join(timeout=5)
                if hasattr(self.vm, 'qmp'):
                    self.vm.qmp.close()
            actions.append(stop_vm)
        if self.channel:
            actions.append(self.channel.close)
        if self.backend:
            actions.append(self.backend.close)
        actions.extend(pool.close for pool in self.pools)
        actions.extend(lambda path=path: path.unlink(missing_ok=True) for path in self.retained)
        for action in actions:
            try:
                action()
            except Exception as error:
                errors.append(str(error))
        return dict(result='FAIL' if errors else 'PASS', errors=errors,
            qemu_exited=self.vm is None or not hasattr(self.vm, 'process') or self.vm.process.poll() is not None,
            pool_paths_removed=all(not pool.path.exists() for pool in self.pools),
            retained_links_removed=all(not path.exists() for path in self.retained))

    def verify(self):
        expected = json.loads((self.inputs / 'expected' / f'{self.worker}.json').read_text())
        rows = []
        for number, turn in enumerate(expected['turns'], 1):
            generation = number + 1
            raw = self.work / 'verify.ext4'
            try:
                if self.system == 'idax':
                    execute(self.args.binaries / 'idax-read-view', self.catalog, f'memory-{generation}', raw, capture_output=True)
                else:
                    layers = json.loads((self.work / f'snapshot-{generation}.json').read_text())['lowers']
                    execute(self.args.binaries / 'comparison-overlaybd-fixture', 'unpack', raw, *layers, capture_output=True)
                checked = execute('e2fsck', '-fn', raw, capture_output=True, text=True)
                for relative, filename in turn['contents'].items():
                    dest = self.work / 'extracted'
                    dest.unlink(missing_ok=True)
                    execute('debugfs', '-R', f'dump /repo/{relative} {dest}', raw, capture_output=True)
                    if dest.read_bytes() != (self.inputs / 'expected' / filename).read_bytes():
                        raise RuntimeError(f'snapshot content mismatch: {relative}')
                    dest.unlink()
                rows.append(dict(generation=generation, result='PASS', files=list(turn['contents']),
                                 e2fsck=checked.stdout + checked.stderr))
            finally:
                raw.unlink(missing_ok=True)
        return rows


def memory_snapshot(sessions, path):
    pids, paths = [], set()
    for session in sessions:
        pid = session.backend.pid if session.system == 'idax' else daemon_pid(session.backend.process.pid, 'uvm-ublk-daemon')
        pids.extend([dict(role='qemu', pid=session.vm.process.pid), dict(role='backend', pid=pid)])
        paths.update(session.backing())
    request = path.with_suffix('.request.json')
    save(request, dict(processes=pids, backing=sorted(map(str, paths)), controller_pid=os.getpid()))
    result = json.loads(subprocess.check_output(['sudo', '-n', sys.executable,
        str(ROOT / 'performance/scripts/memory.py'), str(request)], text=True))
    save(path, result)
    if result['ksm_bytes']:
        raise RuntimeError('KSM pages present in a sharing sample')
    return result


def sample(work, output, inputs, condition, args):
    output.mkdir(parents=True)
    work.mkdir()
    sessions, memory, cleanup = [], [], []
    row = dict(**condition, result='RUNNING', turns=[])
    try:
        started = time.perf_counter_ns()
        for worker in range(condition['vms']):
            sessions.append(Session(work / str(worker), inputs, condition['system'], worker, args))
        row['startup'] = [session.start() for session in sessions]
        row['group_start_ms'] = (time.perf_counter_ns() - started) / 1e6
        def observe(stage):
            if condition['mode'] == 'memory':
                memory.append(dict(stage=stage, **memory_snapshot(sessions, output / f'memory-{stage}.json')))
        observe('ready')
        began = time.perf_counter_ns()
        for session in sessions:
            session.channel.send('BROWSE', {})
        row['browse'] = [session.channel.receive('BROWSED') for session in sessions]
        row['browse_group_ms'] = (time.perf_counter_ns() - began) / 1e6
        observe('shared')
        for number in range(1, 3):
            begin = time.perf_counter_ns()
            preparation = parallel(sessions, lambda s: s.prepare_next()) if number > 1 else [0] * len(sessions)
            for session in sessions:
                session.channel.send('TURN', {})
            workloads = [session.channel.receive('WORKLOAD') for session in sessions]
            observe(f'turn-{number}-dirty')
            checkpoints = parallel(sessions, lambda s: s.checkpoint(number + 1))
            elapsed = (time.perf_counter_ns() - begin) / 1e6
            verified = parallel(sessions, lambda s: s.verify_live())
            row['turns'].append(dict(turn=number, workload=workloads, checkpoint=checkpoints,
                content=verified, next_prepare_ms=preparation, group_ms=elapsed))
            observe(f'turn-{number}-durable')
            save(output / 'summary.json', row)
        row['active_group_ms'] = row['browse_group_ms'] + sum(turn['group_ms'] for turn in row['turns'])
        row['memory'] = memory
        parallel(sessions, lambda s: s.stop_guest())
    finally:
        cleanup = [session.close() for session in sessions]
        save(output / 'cleanup.json', dict(workers=cleanup))
    if any(item['result'] != 'PASS' for item in cleanup):
        raise RuntimeError(f'worker cleanup failed: {cleanup}')
    # All producers and their memory pools have exited before durable roots are read.
    row['snapshots'] = [session.verify() for session in sessions]
    row['result'] = 'PASS'
    save(output / 'summary.json', row)
    return row
