"""OverlayBD block service lifecycle and checkpoint publication adapter.

The service owns disk I/O; BindingManager owns immutable VMM ranges. The guest
controller supplies only logical changes and acknowledges installation.
"""
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import threading

from bindings import BindingManager, require
from checkpoint import Checkpoint, durable, durable_many


class OverlayService:
    def __init__(self, tool, directory, length):
        self.directory = Path(directory)
        self.length = length
        self.storage_workers = {}
        self.directory.mkdir(exist_ok=True)
        self.sockets = tempfile.TemporaryDirectory(prefix='idax-a14-')
        self.data = Path(self.sockets.name) / 'nbd'
        self.control = Path(self.sockets.name) / 'control'
        self.log = (self.directory / 'service.log').open('w')
        self.process = subprocess.Popen([str(tool), str(self.directory), str(self.data),
            str(self.control), str(length)], stdout=self.log, stderr=subprocess.STDOUT)
        try:
            start = time.monotonic()
            while not self.control.exists():
                if self.process.poll() is not None or time.monotonic() - start > 15:
                    raise RuntimeError('OverlayBD service did not start')
                time.sleep(.02)
        except BaseException:
            self.close()
            raise

    @property
    def drive(self):
        return f'nbd:unix:{self.data}'

    def call(self, operation, **kwargs):
        if operation in ('status', 'receipt_changes', 'seal'):
            kwargs.setdefault('compact_receipts', True)
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(60)
            connection.connect(str(self.control))
            connection.sendall(json.dumps(dict(operation=operation, **kwargs)).encode() + b'\n')
            result = json.loads(connection.makefile('rb').readline())
            if 'error' in result:
                raise RuntimeError(result['error'])
            value = result['ok']
            if value.pop('compact_receipts', False):
                identity = value.get('identity') or value['fence']['identity']
                value['pages'] = [dict(identity=identity, logical=p[0], offset=p[1],
                    allocation_generation=p[2], sequence=p[3]) for p in value['pages']]
            return value

    def close(self):
        for worker in self.storage_workers.values():
            worker.close()
        self.storage_workers.clear()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        self.log.close()
        self.sockets.cleanup()


class StorageWorker:
    """One bounded in-memory root cache; durable files remain recovery state."""
    def __init__(self, tool, catalog, directory):
        self.log = (Path(directory) / 'storage-worker.log').open('a')
        self.process = subprocess.Popen([str(tool), '--worker', str(catalog)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, text=True)
        self.lock = threading.Lock()

    def call(self, operation, **kwargs):
        with self.lock:
            if self.process.poll() is not None:
                raise RuntimeError('storage worker exited; checkpoint can be retried from durable state')
            self.process.stdin.write(json.dumps(dict(operation=operation, **kwargs)) + '\n')
            self.process.stdin.flush()
            line = self.process.stdout.readline()
            if not line:
                raise RuntimeError('storage worker closed its reply stream')
            result = json.loads(line)
            if 'error' in result:
                raise RuntimeError(result['error'])
            return result['ok']

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
        if not self.process.stdin.closed:
            self.process.stdin.close()
        self.process.stdout.close()
        self.log.close()


class OverlayCheckpoint(Checkpoint):
    def __init__(self, directory, qmp, catalog, storage_tool, pid, service):
        super().__init__(directory, qmp, catalog, storage_tool, pid)
        self.service = service

    @property
    def storage_worker(self):
        return self.service.storage_workers.get((str(self.storage_tool), str(self.catalog)))

    def preload(self, base):
        """Opt in before pausing the guest. Recreated controllers reuse it."""
        key = (str(self.storage_tool), str(self.catalog))
        worker = self.storage_worker
        if worker is None or worker.process.poll() is not None:
            if worker is not None:
                worker.close()
            worker = StorageWorker(self.storage_tool, self.catalog, self.directory)
            self.service.storage_workers[key] = worker
        start = time.perf_counter_ns()
        worker.call('preload', base=base)
        return (time.perf_counter_ns() - start) / 1e6

    def begin(self, generation, base, old_upper, changes, node='upper0', status=None):
        # A final receipt snapshot taken after guest PREPARE may be reused.
        # seal still atomically checks its epoch and sequence before mutation.
        if status is None:
            status = self.service.call('status')
        require(Path(old_upper).resolve() == Path(status['path']).resolve(), 'stale upper path')
        metadata = Path(old_upper).stat()
        require((metadata.st_dev, metadata.st_ino) ==
                (status['identity']['device'], status['identity']['inode']), 'stale upper identity')
        require(status['length'] == self.service.length, 'stale view length')
        receipts = status['pages']
        require([p['logical'] for p in receipts] == [p['logical'] for p in changes],
                'final OverlayBD delta differs from guest private set')
        require(all(p['identity'] == status['identity'] for p in receipts), 'mixed receipt epochs')
        positions = [dict(logical=p['logical'], offset=p['offset']) for p in receipts]
        reservation = [p for p in positions if p['offset'] is not None]
        if any(p['offset'] is None for p in positions):
            # ZERO uses a separate immutable source. Reserve one extra range
            # and slot even when this view has not previously bound zero.
            reservation.append(dict(offset=max((p['offset'] for p in reservation), default=0) + 8192))
        self.reserve(reservation)
        next_upper = self.service.call('prepare', epoch=status['identity']['epoch'] + 1) if positions else None
        path = self.directory / f'txn-{generation}.json'
        state = dict(generation=generation, base=base, name=f'checkpoint-{generation}',
                     old_upper=status['path'], changes=positions, identity=status['identity'],
                     sequence=status['sequence'], length=status['length'], next_upper=next_upper, phase='intent')
        if not positions:
            state['name'] = base
        if path.exists():
            old = json.loads(path.read_text())
            require(all(old[k] == state[k] for k in ('identity', 'sequence', 'changes', 'base')),
                    'transaction mismatch')
        else:
            durable(path, state)
        return path

    def commit(self, path, fault=None):
        state = json.loads(path.read_text())
        generation = state['generation']
        publication = self.directory / 'published.json'
        if publication.exists():
            require(json.loads(publication.read_text())['generation'] <= generation,
                    'stale checkpoint replay')
        if not state['changes']:
            # No immutable object is needed. Keep the empty writer and reuse
            # the same persistent root; INSTALL may advance the guest token.
            current = self.service.call('status')
            require(current['identity'] == state['identity'] and
                    current['sequence'] == state['sequence'] and not current['pages'],
                    'empty checkpoint became dirty')
            delta = dict(generation=generation, length=state['length'], extents=[],
                         delta=True, sealed_layer=0, index_append_bytes=0,
                         body_copy_bytes=0, empty=True)
            durable(self.directory / f'install-{generation}.json', delta)
            durable(publication, dict(generation=generation, view=state['base'],
                    install=f'install-{generation}.json', guest_pending=True))
            return delta
        sealed = self.service.call('seal', epoch=state['identity']['epoch'], sequence=state['sequence'])
        require(sealed['fence']['identity'] == state['identity'] and
                sealed['fence']['sequence'] == state['sequence'], 'sealed fence mismatch')
        require([dict(logical=p['logical'], offset=p['offset']) for p in sealed['pages']] ==
                state['changes'], 'sealed delta mismatch')
        # The OverlayBD owner has dropped its writer; QEMU only owns an NBD
        # socket. The same data inode will be opened through read-only leases.
        old = Path(state['old_upper'])
        require(old.stat().st_ino == state['identity']['inode'], 'sealed inode changed')
        self._writers_revoked(old)
        state['phase'] = 'sealed'
        durable(path, state)
        if fault == 'after-seal':
            raise RuntimeError('injected after-seal')
        changes_path = self.directory / f'changes-{generation}.json'
        manifest_path = self.directory / f'delta-{generation}.json'
        if not manifest_path.exists():
            if self.storage_worker:
                # The sealed transaction already durably contains this delta.
                # Pass it directly instead of syncing a redundant input file.
                self.storage_worker.call('checkpoint', base=state['base'], name=state['name'],
                    upper=str(old), changes=state['changes'], generation=generation, output=str(manifest_path))
            else:
                durable(changes_path, state['changes'])
                subprocess.run([str(self.storage_tool), str(self.catalog), state['base'], state['name'],
                    str(old), str(changes_path), str(generation), str(manifest_path)], check=True)
        manifest = json.loads(manifest_path.read_text())
        manager = BindingManager(self.qmp)
        delta = manager.publish(manifest)
        if fault == 'after-bind':
            raise RuntimeError('injected after-bind')
        for key in ('sealed_layer', 'index_append_bytes', 'body_copy_bytes'):
            delta[key] = manifest[key]
        layers = {e['page']['layer'] for e in manifest['extents']}
        durable_many([
            (self.directory / f'bindings-{generation}.json',
             [b for b in manager.bindings if b['layer'] in layers]),
            (self.directory / f'install-{generation}.json', delta),
        ])
        durable(self.directory / 'published.json', dict(generation=generation, view=state['name'],
                install=f'install-{generation}.json', guest_pending=True))
        if fault == 'after-publish':
            raise RuntimeError('injected after-publish')
        return delta

    def activate_next(self, path):
        state = json.loads(path.read_text())
        if not state['changes']:
            return self.service.call('status')['identity']
        next_upper = self.service.call('rotate', epoch=state['identity']['epoch'] + 1)
        require(next_upper['identity'] == state['next_upper']['identity'],
                'next upper differs from the pre-seal reservation')
        return next_upper['identity']
