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
    data = dict(path=path, device=device, inode=inode, rdev=info.st_rdev, diskseq=sequence,
                mapped_bytes=size, pid=pid)
    if 'IDAX_FORK_TIMELINE' in backend.session.profile['env']:
        # Cumulative per disk generation, potentially shared with a live sibling.
        disk = Path('/sys/dev/block', f'{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}')
        stats = [int(s) for s in (disk / 'stat').read_text().split()]
        data['restore_io'] = dict(reads=stats[0], read_B=stats[2]*512, read_ms=stats[3],
                                  inflight=stats[8], read_ahead_kib=int((disk / 'queue/read_ahead_kb').read_text()))
        check(int((disk / 'diskseq').read_text()) == sequence, 'RAM disk changed while sampling')
    return data


def audit_ram(events, vms, *, bpo=False, waves=False, terminal_branch=None):
    """Bind each concurrent wave to one RAM device and every cut to one layer chain.

    AgentENV releases its shared ublk device when the last user exits. BPO
    can therefore have two disk generations for a single committed snapshot.
    """
    snapshots, devices, uppers, owners = {}, {}, {}, {}
    readers = {}
    retired = {e['sandbox_id']: e['end_ns'] for e in events if e['kind'] == 'RETIRE'}

    def upper(record):
        item, = [r for r in record['root_sources'] if r['role'] == 'upper']
        return item['device'], item['inode']

    def claim(event, record):
        # Distinct checkpoints can have concurrent children in one beam wave.
        writers = uppers.setdefault(None if waves else event['snapshot_id'], {})
        writable = upper(record)
        previous = writers.get(writable)
        check(previous is None or previous == event['sandbox_id']
              or retired.get(previous, float('inf')) <= event['start_ns'],
              'shared writable root between successors')
        writers[writable] = event['sandbox_id']

    # Independent subtrees can be serialized in the trace in a different
    # order from their physical launches and inode reuse.
    if waves:
        events = sorted(events, key=lambda e: e.get('start_ns', 0))
    for event in events:
        if waves and event['kind'] == 'START':
            claim(event, vms[event['sandbox_id']])
        elif event['kind'] == 'SNAPSHOT':
            layers = event.get('ram_layers')
            check(layers and all(re.fullmatch(r'sha256:[a-f0-9]{64}', layer['digest'])
                                 and layer['size'] > 0 for layer in layers), 'missing committed RAM layers')
            snapshot = event['snapshot_id']
            snapshots[snapshot] = event
            claim(event, event['post_seal_io'])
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
            if waves:
                check(event.get('ram_layers') == save['ram_layers'], 'different wave RAM layers')
                # Release of the last reader permits device recreation, even
                # when a parent in another subtree has a longer-lived reader.
                active = readers.setdefault(snapshot, set())
                active.difference_update([sid for sid in active if retired.get(sid, float('inf')) <= event['start_ns']])
                if not active:
                    devices[snapshot, trunk] = identity
                active.add(event['sandbox_id'])
            check(devices.setdefault((snapshot, trunk), identity) == identity
                  and owners.setdefault(identity, snapshot) == snapshot,
                  'different RAM backings for the same checkpoint')
            claim(event, vm)
    restored = set(owners.values())
    if terminal_branch is not None:
        # A measured prefix can end immediately after publishing a final
        # checkpoint. There is no RAM device until the first restore.
        check(waves and snapshots, 'terminal checkpoint requires a wave')
        last = next(reversed(snapshots))
        save = snapshots[last]
        end = retired.get(save['sandbox_id'])
        releases = [e for e in events if e['kind'] == 'RELEASE' and e['snapshot_id'] == last]
        check(save['branch_id'] == terminal_branch and last not in restored
              and len(releases) == 1 and releases[0]['branch_id'] == terminal_branch
              and end is not None and save['end_ns'] <= end <= releases[0]['start_ns']
              and not any(e['kind'] == 'FORK' and e['start_ns'] >= save['start_ns'] for e in events),
              'invalid terminal checkpoint')
        restored.add(last)
    check(snapshots.keys() == restored, 'missing RAM device generation')
