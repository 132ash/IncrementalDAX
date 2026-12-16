"""Read RAM layer metadata and restored VMM mappings without touching payload pages."""
import json
import os
from pathlib import Path
import re
import stat
import uuid

from ..events import check


def committed_layers(backend, sid, snapshot):
    """Capture the exact ordered digests before the snapshot record is released."""
    check(str(uuid.UUID(snapshot)) == snapshot, 'invalid snapshot ID')
    root = backend.session.output / 'service/snapshot-store/repository'
    if backend.session.profile['build_flavor'] == 'upstream':
        # The locked upstream POSIX store publishes content per snapshot.
        # Its catalog does not expose the integrated build's JSON records.
        record = json.loads((root / 'snapshots' / snapshot / 'snapshot.json').read_bytes())
        check(record['config']['source']['Sandbox']['source_sandbox_id'] == sid
              and record['manifest']['memory_virtual_size'] == backend.session.target['memory_mib'] << 20,
              'upstream RAM layer owner or size mismatch')
        return record['manifest']['memory_layers']
    record = json.loads((root / 'catalog/records' / f'{snapshot}.json').read_bytes())
    check(record['id'] == snapshot and record['source']['Sandbox']['source_sandbox_id'] == sid,
          'RAM layer catalog does not match snapshot owner')
    return record['committed']['memory_layers']


def ram_backing(backend, sid):
    """Bind the private RAM mappings of this owned Firecracker to one disk generation."""
    binding = backend.session.binding
    vm, = [v for v in backend.vm_evidence if v['sandbox_id'] == backend.sandbox_ids[sid]]
    pid = vm['pid']
    check(binding.owned(pid) and binding.resolve(sid)['pid'] == pid, 'wrong restored VMM')
    mapped = set()
    size = 0
    for line in (Path('/proc', str(pid)) / 'maps').read_text().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) != 6 or fields[1] != 'rw-p' or not re.fullmatch(r'/dev/ublkb\d+', fields[5]):
            continue
        lo, hi = (int(x, 16) for x in fields[0].split('-'))
        major, minor = (int(x, 16) for x in fields[3].split(':'))
        mapped.add((fields[5], os.makedev(major, minor), int(fields[4])))
        size += hi - lo
    check(len(mapped) == 1, 'expected one private RAM backing')
    path, device, inode = mapped.pop()
    info = Path(path).stat()
    check(stat.S_ISBLK(info.st_mode) and (device, inode) == (info.st_dev, info.st_ino)
          and path != vm['device'] and binding.resolve(sid)['pid'] == pid, 'RAM device changed')
    sequence = backend.remember_vm_device(path)
    check(sequence is not None, 'missing RAM disk generation')
    return dict(path=path, device=device, inode=inode, rdev=info.st_rdev, diskseq=sequence,
                mapped_bytes=size, pid=pid)


def audit_ram(events, vms, *, bpo=False):
    """Bind each concurrent wave to one RAM device and every cut to one layer chain.

    AgentENV releases its shared ublk device when the last user exits. BPO
    can therefore have two disk generations for a single committed snapshot.
    """
    snapshots, devices, uppers, owners = {}, {}, {}, {}
    retired = {}

    def upper(record):
        item, = [r for r in record['root_sources'] if r['role'] == 'upper']
        return item['device'], item['inode']

    for event in events:
        if event['kind'] == 'RETIRE':
            retired[event['sandbox_id']] = event['end_ns']
        elif event['kind'] == 'SNAPSHOT':
            layers = event.get('ram_layers')
            check(layers and all(re.fullmatch(r'sha256:[a-f0-9]{64}', layer['digest'])
                                 and layer['size'] > 0 for layer in layers), 'missing committed RAM layers')
            snapshot = event['snapshot_id']
            snapshots[snapshot] = event
            uppers[snapshot] = {upper(event['post_seal_io']): event['sandbox_id']}
        elif event['kind'] == 'FORK':
            snapshot = event['snapshot_id']
            vm = vms[event['sandbox_id']]
            ram = event.get('ram_backing')
            check(ram and ram['pid'] == vm['pid'] and ram['path'] != vm['device']
                  and re.fullmatch(r'/dev/ublkb\d+', ram['path'])
                  and 0 < ram['mapped_bytes'] <= vm['memory_mib'] << 20
                  and ram['diskseq'] > 0 and ram['diskseq'] != vm['diskseq'], 'missing or wrong RAM mapping')
            identity = tuple(ram[k] for k in ('path', 'device', 'inode', 'rdev', 'diskseq'))
            check(snapshot in snapshots, 'unknown RAM checkpoint')
            save = snapshots[snapshot]
            trunk = bpo and 'parent_retire' in save and event['branch_id'] == save['branch_id']
            if bpo and 'parent_retire' in save:
                check(event.get('ram_layers') == save['ram_layers'], 'different BPO RAM layers')
                if not trunk:
                    old = save['parent_restore']['sandbox_id']
                    check(retired.get(old, float('inf')) <= event['start_ns'], 'BPO RAM waves overlap')
            check(devices.setdefault((snapshot, trunk), identity) == identity
                  and owners.setdefault(identity, snapshot) == snapshot,
                  'different RAM backings for the same checkpoint')
            writable = upper(vm)
            # A retired parent or BPO trunk can return its inode to the filesystem.
            previous = uppers[snapshot].get(writable)
            check(previous is None or retired.get(previous, float('inf')) <= event['start_ns'],
                  'shared writable root between successors')
            uppers[snapshot][writable] = event['sandbox_id']
    check(snapshots.keys() == set(owners.values()), 'missing RAM device generation')
