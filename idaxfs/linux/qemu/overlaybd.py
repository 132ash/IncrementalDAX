"""OverlayBD block service lifecycle and checkpoint publication adapter.

The service owns disk I/O; BindingManager owns immutable VMM ranges. The guest
controller supplies only logical changes and acknowledges installation.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import threading

from bindings import BindingManager, require, extent_rows
from checkpoint import Checkpoint, durable, durable_many
from handoff import encode as encode_handoff, encode_receipts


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
        self.transport = os.environ.get('IDAX_BLOCK_TRANSPORT', 'nbd')
        require(self.transport in ('nbd', 'ublk'), 'unknown block transport')
        command = [str(tool), str(self.directory), str(self.data), str(self.control), str(length)]
        if self.transport == 'ublk':
            options = []
            for variable, option in [('IDAX_UBLK_DEPTH', '--ublk-depth'),
                                     ('IDAX_UBLK_BUFFER_BYTES', '--ublk-buffer-bytes')]:
                if variable in os.environ:
                    options.append(f'{option}={int(os.environ[variable])}')
            command = ['sudo', '-n', 'setpriv', '--reuid', str(os.getuid()), '--regid', str(os.getgid()),
                       '--init-groups', '--inh-caps=+sys_admin', '--ambient-caps=+sys_admin', '--',
                       *command, '--ublk', *options]
        self.process = subprocess.Popen(command, stdout=self.log, stderr=subprocess.STDOUT)
        try:
            start = time.monotonic()
            while not self.control.exists():
                if self.process.poll() is not None or time.monotonic() - start > 15:
                    raise RuntimeError('OverlayBD service did not start')
                time.sleep(.02)
            self.pid = self.call('metrics')['process_id']
        except BaseException:
            self.close()
            raise

    @property
    def drive(self):
        if self.transport == 'ublk':
            return json.loads((self.directory / 'ublk.json').read_text())['device']
        return f'nbd:unix:{self.data}'

    def call(self, operation, *, expand_receipts=True, **kwargs):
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
            if expand_receipts and value.pop('compact_receipts', False):
                identity = value.get('identity') or value['fence']['identity']
                value['pages'] = [dict(identity=identity, logical=p[0], offset=p[1],
                    allocation_generation=p[2], sequence=p[3]) for p in value['pages']]
            return value

    def close(self):
        for worker in self.storage_workers.values():
            worker.close()
        self.storage_workers.clear()
        try:
            if self.transport == 'ublk' and self.process.poll() is None and self.control.exists():
                self.call('stop_ublk')
        finally:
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
    def __init__(self, directory, qmp, catalog, storage_tool, pid, service, *, compact_handoff=False):
        super().__init__(Path(directory).resolve(), qmp, catalog, storage_tool, pid)
        self.service = service
        self.compact_handoff = compact_handoff
        self.handoff = None
        self.transactions = {}
        self.receipt_payloads = {}

    def transaction(self, path):
        if path not in self.transactions:
            self.transactions[path] = json.loads(path.read_text())
        return self.transactions[path]

    def receipt_payload(self, state):
        changes = state['changes']
        name = changes['binary']
        if name not in self.receipt_payloads:
            self.receipt_payloads[name] = Path(name).read_bytes()
        payload = self.receipt_payloads[name]
        require(len(payload) == changes['count'] * 16, 'truncated receipt file')
        return payload

    @staticmethod
    def empty(state):
        changes = state['changes']
        return not (changes['count'] if isinstance(changes, dict) else len(changes))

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
        self.service.prepare_layout = lambda status: self.prepare_layout(base, status)
        return (time.perf_counter_ns() - start) / 1e6

    def prepare_layout(self, base, status):
        if not status['receipt_pages']:
            return None
        self.preload(base) if self.storage_worker is None or self.storage_worker.process.poll() is not None else None
        record = self.directory / f'prepared-{status["identity"]["epoch"]}.json'
        return self.storage_worker.call('stage', base=base, upper=status['path'],
            identity=status['identity'], from_revision=status['from_revision'],
            revision=status['layout_revision'], chunks=status['chunks'], record=str(record))

    def prepare_handoff(self, status, generation, previous=None, *, changes=None):
        if not status['receipt_pages']:
            return dict(revision=0, pages=0, layer=0, prepared_nodes=0, ranges=[], members={},
                        cursor=status['layout_cursor'])
        candidate = status['prepared']
        revision = status['layout_revision']
        members = dict(previous['members']) if previous else {}
        if previous:
            require(previous['cursor']['identity'] == status['identity'] and
                    previous['cursor']['session'] == status['layout_cursor']['session'], 'prepared layout session changed')
            if previous['revision'] == revision:
                return dict(previous, ranges=[])
            changed = changes if changes is not None else self.service.call(
                'layout_changes', cursor=previous['cursor'], compact_directory=False)
            require(not changed['reset'] and changed['layout_revision'] == revision, 'prepared layout did not converge')
            runs = []
            added = 0
            updates = {}
            for chunk in changed['chunks']:
                old = members.get(chunk['logical'], 0)
                require(chunk['members'] & old == old, 'staged members disappeared')
                new = chunk['members'] & ~old
                added += new.bit_count()
                for run in chunk['runs']:
                    require(run['offset'] is not None, 'staged member needs a stable slot')
                    for page in range(run['first'], run['first'] + run['pages']):
                        if new & (1 << page):
                            runs.append([chunk['logical'] + page * 4096, 4096, 0,
                                         run['offset'] + (page-run['first']) * 4096])
                updates[chunk['logical']] = chunk['members']
            require(previous['pages'] + added == candidate['pages'], 'incomplete staged member stream')
            runs.sort()
            manifest = dict(version=2, delta=True, catalog=str(self.catalog), generation=generation,
                length=status['length'], extents=runs, sources=[dict(layer=candidate['layer'], path=candidate['path'],
                    device=status['identity']['device'], inode=status['identity']['inode'])])
        else:
            manifest = self.storage_worker.call('export_prepared', record=candidate['record'], generation=generation)['manifest']
            updates = {}
            for logical, length, _, _ in manifest['extents']:
                for pos in range(logical, logical+length, 4096):
                    chunk = pos // (64*4096) * (64*4096)
                    updates[chunk] = updates.get(chunk, 0) | (1 << (pos//4096 % 64))
        manager = (previous.get('manager') if previous else None) or BindingManager(self.qmp, preparing=True)
        manager.qmp = self.qmp
        table = manager.publish(manifest, compact=True)
        source_ranges = manifest['extents']
        ranges = []
        j = 0
        for logical, offset, length, binding, version in table['extents']:
            while source_ranges[j][0] + source_ranges[j][1] <= logical:
                j += 1
            physical = source_ranges[j][3] + logical - source_ranges[j][0]
            ranges.append((logical, offset, length, binding, version, physical))
        members.update(updates)
        return dict(revision=revision, pages=candidate['pages'], layer=candidate['layer'],
                    prepared_nodes=candidate['prepared_nodes'], ranges=ranges, members=members,
                    cursor=status['layout_cursor'], manager=manager)

    @staticmethod
    def stage_frame(handoff):
        return {k: handoff[k] for k in ('revision','pages','layer','ranges')}

    def export_delta(self, path):
        state = self.transaction(path)
        if self.empty(state):
            return json.loads((self.directory / f"install-{state['generation']}.json").read_text())
        if self.storage_worker is None or self.storage_worker.process.poll() is not None:
            self.preload(state['base'])
        manifest = self.storage_worker.call('export_prepared', record=state['prepared']['record'], generation=state['generation'])['manifest']
        table = BindingManager(self.qmp).publish(manifest, compact=True)
        published = json.loads((self.directory / f"delta-{state['generation']}.json").read_text())
        return dict(published, **table)

    def begin_staged(self, generation, base, status, count, handoff):
        require(count == status['receipt_pages'] == handoff['pages'], 'guest/backend member count mismatch')
        require(handoff['revision'] == status['layout_revision'], 'staged revision mismatch')
        next_upper = self.service.call('prepare', epoch=status['identity']['epoch'] + 1) if count else None
        state = dict(generation=generation, base=base, name=f'checkpoint-{generation}',
            old_upper=status['path'], changes=dict(count=count), identity=status['identity'],
            sequence=status['sequence'], length=status['length'], next_upper=next_upper, phase='intent',
            prepared=status.get('prepared'), layout_revision=status['layout_revision'], staged={k:handoff[k] for k in ('revision','pages','layer')})
        if not count: state['name'] = base
        path = self.directory / f'txn-{generation}.json'
        if path.exists():
            old = json.loads(path.read_text())
            require(all(old[k] == state[k] for k in ('identity','sequence','changes','base','layout_revision')), 'transaction mismatch')
        else:
            durable(path, state)
        self.transactions[path] = state
        return path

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
        expected = [p['logical'] if isinstance(p, dict) else p for p in changes]
        require([p['logical'] for p in receipts] == expected,
                'final OverlayBD delta differs from guest private set')
        require(all(p['identity'] == status['identity'] for p in receipts), 'mixed receipt epochs')
        reservation = [p['offset'] for p in receipts if p['offset'] is not None]
        if len(reservation) != len(receipts):
            # ZERO uses a separate immutable source. Reserve one extra range
            # and slot even when this view has not previously bound zero.
            reservation.append(max(reservation, default=0) + 8192)
        self.reserve_offsets(reservation)
        next_upper = self.service.call('prepare', epoch=status['identity']['epoch'] + 1) if receipts else None
        payload = None
        if self.compact_handoff:
            payload = encode_receipts(receipts)
            binary = str((self.directory / f'changes-{generation}.bin').resolve())
            positions = dict(binary=binary, count=len(receipts))
        else:
            positions = [dict(logical=p['logical'], offset=p['offset']) for p in receipts]
        path = self.directory / f'txn-{generation}.json'
        state = dict(generation=generation, base=base, name=f'checkpoint-{generation}',
                     old_upper=status['path'], changes=positions, identity=status['identity'],
                     sequence=status['sequence'], length=status['length'], next_upper=next_upper, phase='intent')
        state['compact_handoff'] = self.compact_handoff
        if status.get('prepared'):
            require(status['prepared']['layout_revision'] == status['layout_revision'], 'candidate preparation incomplete')
            state['prepared'] = status['prepared']
        if 'layout_revision' in status:
            state['layout_revision'] = status['layout_revision']
        if not receipts:
            state['name'] = base
        if path.exists():
            old = json.loads(path.read_text())
            require(all(old[k] == state[k] for k in ('identity', 'sequence', 'changes', 'base')),
                    'transaction mismatch')
            if payload is not None:
                require(Path(binary).read_bytes() == payload, 'transaction receipt mismatch')
        else:
            if payload is None:
                durable(path, state)
            else:
                durable_many([(Path(binary), payload), (path, state)])
        if payload is not None:
            self.receipt_payloads[binary] = payload
        self.transactions[path] = state
        return path

    def commit(self, path, fault=None):
        state = self.transaction(path)
        generation = state['generation']
        publication = self.directory / 'published.json'
        if publication.exists():
            require(json.loads(publication.read_text())['generation'] <= generation,
                    'stale checkpoint replay')
        if self.empty(state):
            # No immutable object is needed. Keep the empty writer and reuse
            # the same persistent root; INSTALL may advance the guest token.
            current = self.service.call('status')
            require(current['identity'] == state['identity'] and
                    current['sequence'] == state['sequence'] and not current['pages'],
                    'empty checkpoint became dirty')
            delta = dict(generation=generation, length=state['length'], extents=[],
                         delta=True, sealed_layer=0, index_append_bytes=0,
                         body_copy_bytes=0, empty=True)
            if state.get('staged'): delta.update(staged=True, revision=0, pages=0)
            self._persist_install(generation, delta, state, [])
            durable(publication, dict(generation=generation, view=state['base'],
                    install=f'install-{generation}.json', guest_pending=True))
            return delta
        sealed = self.service.call('seal', epoch=state['identity']['epoch'], sequence=state['sequence'],
                                   descriptor=bool(state.get('prepared')),
                                   **({'layout_revision': state['layout_revision']} if 'layout_revision' in state else {}),
                                   expand_receipts=not state.get('compact_handoff'))
        require(sealed['fence']['identity'] == state['identity'] and
                sealed['fence']['sequence'] == state['sequence'], 'sealed fence mismatch')
        if 'layout_revision' in state:
            require(sealed['layout_revision'] == state['layout_revision'], 'sealed layout mismatch')
        if state.get('prepared'):
            pass  # The candidate is tied to the acknowledged layout revision.
        elif state.get('compact_handoff'):
            positions = encode_receipts((p[:2] for p in sealed['pages']))
            require(positions == self.receipt_payload(state), 'sealed delta mismatch')
        else:
            positions = [dict(logical=p['logical'], offset=p['offset']) for p in sealed['pages']]
            require(positions == state['changes'], 'sealed delta mismatch')
        # The OverlayBD owner has dropped its writer; QEMU only owns an NBD
        # socket. The same data inode will be opened through read-only leases.
        old = Path(state['old_upper'])
        require(old.stat().st_ino == state['identity']['inode'], 'sealed inode changed')
        if not state.get('staged'):
            self._writers_revoked(old)
        # In the staged NBD path the service owns every writable source fd.
        # Seal closes those writers; QEMU admits only O_RDONLY candidate fds.
        state['phase'] = 'sealed'
        durable(path, state)
        if fault == 'after-seal':
            raise RuntimeError('injected after-seal')
        changes_path = self.directory / f'changes-{generation}.json'
        manifest_path = self.directory / f'delta-{generation}.json'
        if not manifest_path.exists():
            if state.get('prepared'):
                if self.storage_worker is None or self.storage_worker.process.poll() is not None:
                    self.preload(state['base'])
                self.storage_worker.call('publish_prepared', record=state['prepared']['record'],
                    name=state['name'], identity=state['identity'], revision=state['layout_revision'],
                    generation=generation, output=str(manifest_path), descriptor=bool(state.get('staged')))
            elif self.storage_worker:
                # The sealed transaction already durably contains this delta.
                # Pass it directly instead of syncing a redundant input file.
                self.storage_worker.call('checkpoint', base=state['base'], name=state['name'],
                    upper=str(old), changes=state['changes'], generation=generation, output=str(manifest_path), compact=True)
            else:
                durable(changes_path, state['changes'])
                subprocess.run([str(self.storage_tool), str(self.catalog), state['base'], state['name'],
                    str(old), str(changes_path), str(generation), str(manifest_path), "--compact"], check=True)
        manifest = json.loads(manifest_path.read_text())
        if state.get('staged'):
            activated = []
            for source in manifest['sources']:
                activated.extend(self.qmp.execute('x-idax-activate', {'layer': source['layer'], 'device-id': source['device'], 'inode': source['inode']}))
            delta = dict(generation=generation, length=state['length'], extents=[], staged=True,
                         revision=state['layout_revision'], pages=state['changes']['count'])
        else:
            manager = BindingManager(self.qmp)
            delta = manager.publish(manifest, compact=bool(state.get('compact_handoff')))
        if fault == 'after-bind':
            raise RuntimeError('injected after-bind')
        for key in ('sealed_layer', 'index_append_bytes', 'body_copy_bytes'):
            delta[key] = manifest[key]
        layers = {s['layer'] for s in manifest['sources']} if manifest['version'] in (2, 3) else {
            s['page']['layer'] for _, _, s, _ in extent_rows(manifest, validated=True)}
        self._persist_install(generation, delta, state,
            activated if state.get('staged') else [b for b in manager.bindings if b['layer'] in layers])
        durable(self.directory / 'published.json', dict(generation=generation, view=state['name'],
                install=f'install-{generation}.json', guest_pending=True))
        if fault == 'after-publish':
            raise RuntimeError('injected after-publish')
        return delta

    def _persist_install(self, generation, delta, state, bindings):
        install = delta
        entries = []
        if state.get('compact_handoff'):
            self.handoff = encode_handoff(delta, self.receipt_payload(state))
            name = f'handoff-{generation}.bin'
            entries.append((self.directory / name, self.handoff))
            install = {k: v for k, v in delta.items() if k != 'extents'}
            install.update(handoff=name, extent_count=len(delta['extents']))
        entries.extend([
            (self.directory / f'bindings-{generation}.json',
             bindings),
            (self.directory / f'install-{generation}.json', install),
        ])
        durable_many(entries)

    def activate_next(self, path):
        state = self.transaction(path)
        if self.empty(state):
            return self.service.call('status')['identity']
        next_upper = self.service.call('rotate', epoch=state['identity']['epoch'] + 1)
        require(next_upper['identity'] == state['next_upper']['identity'],
                'next upper differs from the pre-seal reservation')
        if self.storage_worker is not None:
            self.preload(state['name'])
        return next_upper['identity']
