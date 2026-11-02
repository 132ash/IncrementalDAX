#!/usr/bin/env python3
"""Two VMs share asynchronously prepared HTTP bytes with independent bindings."""
import argparse
import ctypes as C
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mmap
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

ROOT = next(p for p in Path(__file__).resolve().parents if (p / 'Cargo.toml').is_file())
sys.path.insert(0, str(ROOT / 'tests/guest/shared'))
from run import VM, fixture, initrd, save, run
from bindings import BindingManager
from publication import PublicationQueue
from checkpoint import Checkpoint
from qmp import QMPError


def sparse_manifest(manifest, missing):
    extents = []
    for e in manifest['extents']:
        start, end = e['logical'], e['logical'] + e['length']
        cuts = [start] + sorted(p for p in missing for p in (p, p + 4096) if start < p < end) + [end]
        for left, right in zip(cuts, cuts[1:]):
            if left in missing:
                continue
            advance = left - start
            extents.append(dict(e, logical=left, length=right - left,
                                file_offset=e['file_offset'] + advance,
                                page=dict(e['page'], offset=e['page']['offset'] + advance)))
    return dict(manifest, delta=True, extents=extents)


class Service:
    def __init__(self, work, catalog, address):
        self.process = subprocess.Popen([str(ROOT / 'target/debug/idax-prepare'), str(catalog),
                         str(work / 'http-source'), address], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=(work / 'prepare.log').open('w'), text=True, bufsize=1)
        self.info = json.loads(self.process.stdout.readline())

    def call(self, op, **args):
        self.process.stdin.write(json.dumps(dict(op=op, **args)) + '\n')
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        assert line, 'preparation service exited'
        return json.loads(line)

    def result(self, key, timeout=10):
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            result = self.call('poll', id=key)
            if not result.get('pending'):
                return result
            time.sleep(0.02)
        raise TimeoutError(key)

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=35)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def resident(path):
    libc = C.CDLL(None, use_errno=True)
    libc.mmap.restype = C.c_void_p
    libc.mmap.argtypes = [C.c_void_p, C.c_size_t, C.c_int, C.c_int, C.c_int, C.c_long]
    libc.mincore.argtypes = [C.c_void_p, C.c_size_t, C.c_void_p]
    libc.munmap.argtypes = [C.c_void_p, C.c_size_t]
    with open(path, 'rb') as f:
        address = libc.mmap(None, 4096, mmap.PROT_READ, mmap.MAP_SHARED, f.fileno(), 0)
        assert address != C.c_void_p(-1).value
        vector = C.c_ubyte()
        assert libc.mincore(address, 4096, C.byref(vector)) == 0
        libc.munmap(address, 4096)
        return bool(vector.value & 1)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--profile', choices=('basic', 'kasan', 'kcsan'), default='basic')
    p.add_argument('--pressure', action='store_true', help='8 seconds of reclaim in an isolated test cgroup')
    p.add_argument('--validation-dir', type=Path, default=ROOT / 'results/guest-reclaim')
    args = p.parse_args()
    args.validation_dir.mkdir(parents=True, exist_ok=True)
    (args.validation_dir / f'{args.profile}-summary.json').unlink(missing_ok=True)
    start = time.monotonic()
    work = ROOT / 'runtime/runs' / f'a13-{args.profile}-{time.time_ns()}'
    work.mkdir(parents=True)
    print(f'A13 artifacts: {work}', flush=True)
    gate, requested = threading.Event(), threading.Event()
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            offset, length = map(int, self.path.strip('/').split('/'))
            calls.append(offset)
            if offset == 0:
                requested.set()
                if not gate.wait(20):
                    self.send_error(504)
                    return
            if offset == 3 * 4096:
                self.send_error(503)
                return
            data = (b'R' if offset == 0 else b'S') * length
            self.send_response(200)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    vm = peer = service = None
    group = None
    try:
        with (ROOT / 'runtime/images/rootfs.lock').open('a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            manifest = fixture(work)
            blocks = json.loads((work / 'fixture.json').read_text())['blocks']
            missing = [blocks[2] * 4096, blocks[6] * 4096]
            sparse = sparse_manifest(manifest, missing)
            service = Service(work, manifest['catalog'], f'127.0.0.1:{server.server_port}')
            assert service.call('save-view', base='view1', name='async-view', pages=[
                {'logical': missing[0], 'offset': 0}, {'logical': missing[1], 'offset': 4096}])['saved']
            upper = work / 'upper.data'
            with upper.open('xb') as f:
                f.truncate(32 << 20)
            ramdisk = initrd(work, 'A13')
            vm = VM(work, args.profile, ramdisk, suite='A13', drives=[upper])
            peer = VM(work, args.profile, ramdisk, peer=True, suite='A13')
            if args.pressure:
                group = f'idax-a9-a13-{os.getpid()}'
                run('sudo', '-n', sys.executable, ROOT / 'tests/guest/shared/pressure.py', 'setup', group,
                    str(vm.process.pid), str(peer.process.pid), str(service.process.pid))
            publishers = {}
            for name, machine in (('main', vm), ('peer', peer)):
                table = machine.manager.publish(sparse)
                for logical, token in zip(missing, (101, 102)):
                    table['extents'].append(dict(logical=logical, offset=0, length=4096,
                                                 binding=(1 << 64) - 1, generation=token))
                table['extents'].sort(key=lambda e: e['logical'])
                save(work / f'table-{name}.json', table)
                pub = PublicationQueue(machine.qmp, manifest['catalog'], manifest['length'], limit=2)
                publishers[name] = pub
                machine.qmp.execute('cont')
            vm.wait('A13_PENDING main')
            peer.wait('A13_PENDING peer')
            slow_request = service.call('submit', id='slow-main', offset=0, generation=1)
            assert slow_request['accepted']
            assert requested.wait(5)
            assert service.call('submit', id='slow-peer', offset=0, generation=1)['accepted']
            fast_request = service.call('submit', id='fast', offset=4096, generation=1)
            assert fast_request['accepted']
            for pub in publishers.values():
                pub.enqueue('slow', missing[0], 1, 101, slow_request['source_key'])
                pub.enqueue('fast', missing[1], 1, 102, fast_request['source_key'])
                try:
                    pub.enqueue('overflow', missing[0], 1, 103, slow_request['source_key'])
                except ValueError:
                    pass
                else:
                    raise AssertionError('publication queue is unbounded')
            fast = service.result('fast')
            assert fast['ready'] and service.call('poll', id='slow-main')['pending']
            # Garbage collection runs while unrelated HTTP preparation is blocked.
            assert service.info['layer'] not in service.call('gc')['collected']
            assert service.call('submit', id='error', offset=3 * 4096, generation=1)['accepted']
            assert 'HTTP' in service.result('error')['failed']
            service.call('cancel', id='error')
            canceled = PublicationQueue(vm.qmp, manifest['catalog'], manifest['length'], limit=1)
            canceled.enqueue('canceled', missing[1], 1, 105, fast_request['source_key'])
            canceled.cancel('canceled')
            before_bindings = vm.qmp.execute('x-query-idax')
            for queue, key, generation in ((canceled, 'canceled', 1), (publishers['main'], 'fast', 99)):
                try:
                    queue.bind(key, fast, generation)
                except ValueError:
                    pass
                else:
                    raise AssertionError('canceled/stale publication accepted')
            try:
                publishers['main'].bind('fast', dict(fast, source_key='wrong source'), 1)
            except ValueError:
                pass
            else:
                raise AssertionError('wrong source receipt accepted')
            assert vm.qmp.execute('x-query-idax') == before_bindings
            # A failed VMM bind leaves bytes ready but not address-ready.
            original_execute = vm.qmp.execute
            def reject(name, args=None, fd=None):
                if name == 'x-idax-bind-ranges':
                    ranges = [dict(r) for r in args['ranges']]
                    ranges[0]['offset'] += 1
                    args = dict(args, ranges=ranges)
                return original_execute(name, args, fd)
            vm.qmp.execute = reject
            try:
                publishers['main'].bind('fast', fast, 1)
            except QMPError:
                pass
            else:
                raise AssertionError('bind error not propagated')
            finally:
                vm.qmp.execute = original_execute
            request = publishers['main'].requests['fast']
            assert request.bytes_ready and not request.address_ready
            for name in ('main', 'peer'):
                save(work / f'fast-{name}.json', publishers[name].bind('fast', fast, 1))
            vm.wait('A13_FAST main')
            peer.wait('A13_FAST peer')
            for pub in publishers.values():
                pub.acknowledge('fast', True)
            # Cancel only one waiter; the peer still needs the same running read.
            service.call('cancel', id='slow-main')
            gate.set()
            slow = service.result('slow-peer')
            assert slow['ready']
            for name in ('main', 'peer'):
                save(work / f'slow-{name}.json', publishers[name].bind('slow', slow, 1))
            vm.wait('A13_READY main')
            peer.wait('A13_READY peer')
            publishers['main'].acknowledge('slow', False)  # parent is private; local child owns binding
            publishers['peer'].acknowledge('slow', True)
            records = {name: machine.qmp.execute('x-query-idax') for name, machine in (('main', vm), ('peer', peer))}
            for receipt in (fast, slow):
                identities = []
                for bindings in records.values():
                    b = next(b for b in bindings if b['inode'] == receipt['inode'] and b['device'] == receipt['device'])
                    identities.append((b['device'], b['inode'], b['file-offset']))
                assert identities[0] == identities[1]
            service.call('release', id='fast')
            service.call('release', id='slow-peer')
            assert service.info['layer'] not in service.call('gc')['collected']  # VMM leases now own bytes
            before = [resident(r['path']) for r in (slow, fast)]
            assert all(before)
            pressure = None
            if args.pressure:
                completed = run('sudo', '-n', sys.executable, ROOT / 'tests/guest/shared/pressure.py', 'stress', group,
                                stdout=subprocess.PIPE, text=True, timeout=45)
                pressure = json.loads(completed.stdout)
                save(work / 'pressure.json', pressure)
            after = [resident(r['path']) for r in (slow, fast)]
            if args.pressure:
                assert not all(after), ('prepared bytes were not reclaimed', after)
            save(work / 'pressure-done.json', {})
            vm.wait('A13_LOCAL_RELEASED')
            main_binding = next(b for b in vm.qmp.execute('x-query-idax') if b['inode'] == slow['inode'])
            BindingManager(vm.qmp).unbind(main_binding)
            save(work / 'main-unbound.json', {})
            peer.wait('A13_PEER_SURVIVED_UNBIND')
            assert all(resident(r['path']) for r in (slow, fast))
            save(work / 'checkpoint-go.json', {})
            vm.wait('A13_CHECKPOINT_PREPARED')
            changes = json.loads(next(s.split('A13_CHECKPOINT_PREPARED ', 1)[1]
                                     for s in reversed(vm.seen) if 'A13_CHECKPOINT_PREPARED ' in s))
            controller = Checkpoint(work / 'checkpoint', vm.qmp, manifest['catalog'],
                                    ROOT / 'target/debug/idax-control', vm.process.pid)
            txn = controller.begin(2, 'async-view', upper, changes)
            save(work / 'checkpoint-reserved.json', {})
            vm.wait('A13_CHECKPOINT_DETACHED')
            save(work / 'checkpoint-install.json', controller.commit(txn))
            vm.wait('A13_CHECKPOINT_FINISHED')
            controller.finish(2)
            assert service.call('delete-view', name='async-view')['deleted']
            assert service.call('delete-view', name='checkpoint-2')['deleted']
            save(work / 'finish.json', {})
            vm.wait('A13_GUEST_PASS')
            peer.wait('A13_GUEST_PASS')
            for machine in (vm, peer):
                machine.process.wait(timeout=30)
                machine.reader.join(timeout=5)
                assert machine.process.returncode == 0
                assert not re.search(r'WARNING:|BUG:|KASAN:|KCSAN:|Oops:|possible circular|blocked for more than', machine.log.read_text())
            stats = service.call('stats')
            assert calls.count(0) == calls.count(4096) == calls.count(3 * 4096) == 1, calls
            assert stats['outstanding'] == 0
            # Once all guests/VMMs close, no hidden worker pin prevents collection.
            vm.close()
            peer.close()
            collected = service.call('gc')['collected']
            assert service.info['layer'] in collected
            save(work / 'summary.json', {'result': 'PASS', 'profile': args.profile,
                 'seconds': time.monotonic() - start, 'source_reads': calls, 'queue': stats,
                 'bytes_and_vm_ready_separate': True, 'late_completion_preserves_private': True,
                 'same_host_objects_across_vms': True, 'one_vm_unbind_peer_survives': True,
                 'residency_before': before, 'residency_after_pressure': after,
                 'natural_reclaim': pressure is not None, 'gc_after_last_lease': True,
                 'checkpoint_after_ready_and_late_generation_rejected': True})
            print(f'A13_HOST_PASS profile={args.profile}', flush=True)
    finally:
        gate.set()
        for machine in (vm, peer):
            if machine:
                machine.close()
        if service:
            service.close()
        server.shutdown()
        server.server_close()
        if group:
            run('sudo', '-n', sys.executable, ROOT / 'tests/guest/shared/pressure.py', 'cleanup', group)
        for name in ('main.log', 'peer.log', 'main-kvm.log', 'peer-kvm.log', 'summary.json', 'pressure.json', 'prepare.log'):
            if (work / name).exists():
                shutil.copy2(work / name, args.validation_dir / f'{args.profile}-{name}')


if __name__ == '__main__':
    main()
