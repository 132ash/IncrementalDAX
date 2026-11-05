"""Recoverable host half of the pause-window checkpoint protocol.

The guest controller owns task suspension and PREPARE/DETACH/INSTALL/FINISH.
This module owns independent files, block graph rotation, immutable binding and
publication. A published generation is never inferred from a local JSON alone.
"""
import fcntl
import json
import os
from pathlib import Path
import subprocess

from bindings import BindingManager, CAPACITY, require


def durable(path, value):
    durable_many([(path, value)])


def durable_many(entries):
    """Persist peers in one phase; a commit marker must be a later call.

    All payload files are synced before any rename; one final directory sync
    covers all names. A crash may leave only some peers renamed, so recovery
    must replay this phase rather than treating its members as a transaction.
    """
    entries = [(Path(path), value) for path, value in entries]
    if not entries:
        return
    parent = entries[0][0].parent
    require(all(path.parent == parent for path, _ in entries), 'durable batch spans directories')
    pending = [path.with_suffix('.pending') for path, _ in entries]
    require(len(set(pending)) == len(pending), 'duplicate durable batch path')
    payloads = [value if isinstance(value, bytes) else
                json.dumps(value, separators=(',', ':')).encode() for _, value in entries]
    for temporary, payload in zip(pending, payloads):
        with temporary.open('wb') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
    for temporary, (path, _) in zip(pending, entries):
        temporary.replace(path)
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Checkpoint:
    def __init__(self, directory, qmp, catalog, storage_tool, pid):
        self.directory = Path(directory)
        self.directory.mkdir(exist_ok=True)
        self.qmp, self.catalog = qmp, Path(catalog)
        self.storage_tool, self.pid = storage_tool, pid

    def reserve(self, changes):
        self.reserve_offsets(c['offset'] for c in changes)

    def reserve_offsets(self, offsets):
        manager = BindingManager(self.qmp)
        # Upper slots are dense even when logical dirty pages are scattered.
        offsets = sorted(offsets)
        require(len(offsets) <= CAPACITY // 4096, 'too many changed pages')
        require(all(o >= 0 and o % 4096 == 0 for o in offsets), 'invalid upper offset')
        require(len(set(offsets)) == len(offsets), 'duplicate upper offset')
        runs = []
        for off in offsets:
            if runs and runs[-1][0] + runs[-1][1] == off:
                runs[-1][1] += 4096
            else:
                runs.append([off, 4096])
        planned = list(manager.bindings)
        for _, length in runs:
            index, offset = manager._allocate(length, planned)
            planned.append(dict(index=index, offset=offset, length=length))

    def begin(self, generation, base, old_upper, changes, node='upper0'):
        path = self.directory / f'txn-{generation}.json'
        if path.exists():
            state = json.loads(path.read_text())
            require(state['changes'] == changes and state['old_upper'] == str(old_upper), 'transaction mismatch')
            return path
        self.reserve(changes)
        state = dict(generation=generation, base=base, name=f'checkpoint-{generation}',
                     old_upper=str(old_upper), new_upper=str(self.directory / f'upper-{generation}.data'),
                     changes=changes, node=node, phase='intent')
        durable(path, state)
        return path

    def _writers_revoked(self, path):
        identity = (path.stat().st_dev, path.stat().st_ino)
        for fd in Path(f'/proc/{self.pid}/fd').iterdir():
            try:
                st = fd.stat()
                if (st.st_dev, st.st_ino) != identity:
                    continue
                info = Path(f'/proc/{self.pid}/fdinfo/{fd.name}').read_text()
            except FileNotFoundError:
                continue
            flags = int(next(s.split()[1] for s in info.splitlines() if s.startswith('flags:')), 8)
            require(flags & os.O_ACCMODE == os.O_RDONLY, 'QEMU still owns a writable old-upper fd')

    def commit(self, path, fault=None):
        """Call only after guest DETACH. Replays actual QMP state on retry."""
        state = json.loads(path.read_text())
        generation = state['generation']
        publication = self.directory / 'published.json'
        if publication.exists():
            require(json.loads(publication.read_text())['generation'] <= generation,
                    'stale checkpoint replay')
        fresh, old = Path(state['new_upper']), Path(state['old_upper'])
        if not fresh.exists():
            with fresh.open('xb') as f:
                f.truncate(old.stat().st_size)
                f.flush()
                os.fsync(f.fileno())
        file_node = f'checkpoint-file-{generation}'
        nodes = {n['node-name']: n for n in self.qmp.execute('query-named-block-nodes')}
        if file_node not in nodes:
            self.qmp.execute('blockdev-add', {'driver': 'file', 'filename': str(fresh), 'node-name': file_node})
        nodes = {n['node-name']: n for n in self.qmp.execute('query-named-block-nodes')}
        if nodes[state['node']]['image']['filename'] != str(fresh):
            self.qmp.execute('blockdev-reopen', {'options': [
                {'driver': 'raw', 'node-name': state['node'], 'file': file_node}]})
        # Explicit blockdev-add roots from earlier rounds need an explicit del.
        for name, node in nodes.items():
            if name.startswith('checkpoint-file-') and name != file_node and node['image']['filename'] == str(old):
                self.qmp.execute('blockdev-del', {'node-name': name})
        self._writers_revoked(old)
        old.chmod(0o444)
        with old.open('rb') as f:
            os.fsync(f.fileno())
        state['phase'] = 'sealed'
        durable(path, state)
        if fault == 'after-seal':
            raise RuntimeError('injected after-seal')
        changes_path = self.directory / f'changes-{generation}.json'
        durable(changes_path, state['changes'])
        manifest_path = self.directory / f'delta-{generation}.json'
        # The prepared root pins immutable objects before any VMM binding.
        # Replaying an already-produced manifest avoids rewriting index nodes.
        if not manifest_path.exists():
            subprocess.run([str(self.storage_tool), str(self.catalog), state['base'], state['name'],
                            str(old), str(changes_path), str(generation), str(manifest_path)], check=True)
        manifest = json.loads(manifest_path.read_text())
        manager = BindingManager(self.qmp)  # a restarted controller queries real bindings
        if fault == 'after-bind':
            manager.bind(manifest, manifest['extents'][0])
            raise RuntimeError('injected after-bind')
        delta = manager.publish(manifest)
        delta['sealed_layer'] = manifest['sealed_layer']
        delta['index_append_bytes'] = manifest['index_append_bytes']
        delta['body_copy_bytes'] = manifest['body_copy_bytes']
        # Persist acknowledged addresses before publication. This is a runtime
        # restore layout, separate from storage layer/offset identities.
        durable(self.directory / f'bindings-{generation}.json',
                [b for b in manager.bindings if b['layer'] == manifest['sealed_layer']])
        durable(self.directory / f'install-{generation}.json', delta)
        durable(self.directory / 'published.json', {'generation': generation, 'view': state['name'],
                'install': f'install-{generation}.json', 'guest_pending': True})
        state['phase'] = 'published'
        durable(path, state)
        if fault == 'after-publish':
            raise RuntimeError('injected after-publish')
        return delta

    def finish(self, generation):
        state = json.loads((self.directory / 'published.json').read_text())
        require(state['generation'] == generation, 'stale guest finish acknowledgement')
        state['guest_pending'] = False
        durable(self.directory / 'published.json', state)
