"""Check IDAX bundles before release. Only read metadata and stat payload files."""
from hashlib import sha256
import fcntl
import json
import os
from pathlib import Path
import stat
from uuid import UUID

from ..backends import DEMAND, IDAX, NATIVE_BACKENDS, STATIC, ZERO_POLICY
from ..events import check


PARTS = ('data', 'index')
# RPC time includes ioctl time. Source preparation overlaps guest handoff.
CAPTURE_STAGES = (
    'freeze_ns', 'seal_root_ns', 'broker_root_ns', 'guest_root_ns', 'ranges_calls',
    'range_rows', 'ranges_vsock_ns', 'ranges_ioctl_ns', 'handoff_calls',
    'guest_handoff_ns', 'guest_handoff_ioctl_ns', 'prepare_source_calls',
    'prepare_source_rpc_ns', 'source_ioctl_ns', 'source_ioctl_count',
    'hints_update_ns', 'report_free_ns', 'report_free_ioctl_ns', 'pre_sync_ns',
    'freeze_ioctl_ns', 'dirty_kb', 'writeback_kb', 'drain_ns',
    'ranges_tx_bytes', 'ranges_rx_bytes', 'ranges_encode_ns', 'ranges_decode_ns',
    'ranges_exchange_ns', 'handoff_tx_bytes', 'handoff_rx_bytes', 'handoff_encode_ns',
    'handoff_decode_ns', 'handoff_exchange_ns',
)
PHASES = {'SNAPSHOT': ('capture', 'publish'), 'FORK': ('clone', 'restore')}


def _read(path):
    return json.loads(path.read_text())


def _resolved(path):
    """Pin the actual object during the Linux path and inode checks.

    The kernel already walks every component on open. Avoid separately
    resolving every ancestor in Python for each source and alias. Recheck the
    canonical name before returning. No file contents or atime are touched.
    """
    fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
    try:
        resolved = Path(os.readlink(f'/proc/self/fd/{fd}'))
        info = os.fstat(fd)
        check(resolved.is_absolute() and os.path.samestat(info, resolved.stat()),
              'native object renamed or unlinked during inspection')
        return resolved, info
    finally:
        os.close(fd)


def _file(path, directory, writable):
    path, info = _resolved(path)
    check(path.parent == directory and stat.S_ISREG(info.st_mode)
          and bool(info.st_mode & 0o222) == writable, 'unexpected native file location or permissions')
    return dict(identity=[info.st_dev, info.st_ino], bytes=info.st_size)


def _upper(config, directory, writable):
    return {key: _file(config[key], directory, writable) for key in PARTS}


def _sources(root):
    result = []
    for slot, source in enumerate(root['sources']):
        if source is None:
            continue
        path = Path(source['path'])
        info = _file(path, _resolved(path.parent)[0], False)
        check(info['bytes'] == source['bytes'], 'native source length mismatch')
        result.append(dict(info, slot=slot, live_bytes=root['source_sectors'][slot] * 512))
    return result


def _root_bindings(root, metadata, directory):
    """Join actual body/node inodes to VMM bindings, independent of hard-link names."""
    bindings = {}
    for item in metadata['bindings']:
        info = _file(item['path'], directory, False)
        identity = tuple(info['identity'])
        check(identity == (item['device'], item['inode']) and identity not in bindings
              and item['file_size'] == item['length'] == info['bytes'] and item['file_offset'] == 0,
              'invalid DAX binding identity')
        bindings[identity] = dict(binding=item['index'], generation=item['generation'],
                                  offset=item['offset'], length=item['length'])
    result = []
    for kind, key in enumerate(('sources', 'nodes')):
        for slot, row in enumerate(root[key]):
            if row is None:
                continue
            info = _file(row['path'], directory, False)
            identity = tuple(info['identity'])
            check(identity in bindings and info['bytes'] == row['bytes'], 'unbound DAX source')
            result.append(dict(kind=kind, slot=slot, identity=info['identity'], **bindings[identity]))
    return result


def _bundle(directory, fair=False):
    metadata = _read(directory / 'idax.json')
    image = _read(directory / 'image.json')
    root = _read(directory / 'root.json')
    check(metadata['version'] == root['version'] == 1
          and Path(metadata['image']).samefile(directory / 'image.json')
          and Path(metadata['root']).samefile(directory / 'root.json')
          and Path(image['nativeIndex']).samefile(metadata['root'])
          and image['upper'] == metadata.get('private_upper', {}), 'inconsistent IDAX snapshot bundle')
    metrics = metadata['metrics']
    sealed = metadata['sealed']
    sources = _sources(root)
    check(all(Path(s['path']).parent == directory for s in root['sources'] if s), 'foreign root source')
    capture = dict(tx=metadata['tx'], generation=root['generation'], sources=sources,
                   private_upper='private_upper' in metadata,
                   incremental_seal=metrics['incremental_seal'], handoff_enabled=metrics['handoff_enabled'],
                   installed_pages=metrics['installed_pages'], native_checkpoint_ns=metrics['native_checkpoint_ns'],
                   handoff_ns=metrics['handoff_ns'], private_upper_flushed=sealed.get('private_upper_flushed', False),
                   block_index=sealed.get('block_index'), seal_ns=sealed.get('seal_ns'))
    if "native_io" in sealed:
        capture["native_io"] = sealed["native_io"]
        capture["allocated"] = {
            table: [dict(slot=i, bytes=Path(r["path"]).stat().st_blocks * 512,
                         generation=r["generation"]) for i, r in enumerate(root[table]) if i and r]
            for table in ("sources", "nodes")
        }
        capture["freeze_io"] = [metrics["native_before_freeze"], metrics["native_after_freeze"]]
    upper = _upper(image['upper'], directory, False) if capture['private_upper'] else {}
    if 'base_installed_pages' in metrics or 'incremental_installed_pages' in metrics:
        capture.update(base_installed_pages=metrics['base_installed_pages'],
                       incremental_installed_pages=metrics['incremental_installed_pages'])
    if fair:
        if 'handoff_budget_us' in metrics:
            capture.update({key: metrics[key] for key in ('handoff_budget_us', 'handoff_budget_exhausted',
                                                         'handoff_compact')})
        if 'handoff_min_bytes' in metrics:
            capture.update({key: metrics[key] for key in ('handoff_min_bytes', 'handoff_deferred',
                                                         'visited_inodes', 'candidate_pages')})
        capture.update(stages={k: metrics[k] for k in CAPTURE_STAGES if k in metrics},
                       guest_root=metrics['guest_root'], bindings=_root_bindings(root, metadata, directory),
                       previous_upper=metrics['previous_upper'], sealed_bytes=metrics['sealed_bytes'],
                       sealed_generation=sealed['generation'], payload_copy_bytes=sealed['payload_copy_bytes'],
                       compaction=sealed.get('compaction'),
                       freeze_start=metrics['native_before_freeze']['write_bytes'],
                       freeze_end=metrics['native_after_freeze']['write_bytes'])
    return capture, upper, metadata.get('upper_copies', {})


def _work(backend, sid):
    """Reuse the sandbox-to-VMM binding and storage PID already verified at boot."""
    session = backend.session
    ksm, = [r for r in backend.ksm_states if r['sandbox_id'] == backend.sandbox_ids[sid]]
    vm = next(r for r in reversed(backend.vm_evidence) if r['pid'] == ksm['pid'])
    vmm = Path('/proc', str(vm['pid']))
    native = Path('/proc', str(vm['storage_pid']))
    work = (vmm / 'cwd').resolve(strict=True)
    args = (native / 'cmdline').read_bytes().decode().split('\0')
    check(work.is_relative_to(session.output) and session.binding.owned(vm['pid'])
          and session.binding.owned(vm['storage_pid'])
          and (vmm / 'exe').samefile(session.target['artifacts']['firecracker'])
          and (native / 'exe').samefile(session.target['artifacts']['idax-native'])
          and Path(args[2]).samefile(work / 'native'), 'wrong native VM or storage process')
    return work, args[1]


def _collect(output, work, command, snapshot, kind, *, fair=False):
    check(str(UUID(snapshot)) == snapshot, 'noncanonical snapshot ID')
    published = output / 'service/snapshot-store/repository/snapshots' / snapshot / 'idax'
    capture, saved, copies = _bundle(published, fair)
    native = work / 'native'
    image = _read(native / 'image.json')
    active = _upper(image['upper'], native, True)
    live_root = _read(Path(image['nativeIndex']))
    check(capture['generation'] == live_root['generation'] and capture['sources'] == _sources(live_root),
          'active root differs from published DAX snapshot')
    result = dict(capture=capture, saved=saved, active=active, command=command, copies=copies)
    if fair:
        result.update(snapshot_id=snapshot, guest_ack=_read(work / 'idax-root-ack.json'))
        check(not (work / 'idax-upper-restore.json').exists(), 'unexpected private restore')
        frozen = _read(published / 'root.json')
        for key in ('nodes', 'sources'):
            for live, saved_row in zip(live_root[key], frozen[key], strict=True):
                if live is not None:
                    check(saved_row is not None and Path(live['path']).samefile(saved_row['path']),
                          'live DAX index resource differs from sealed inode')
                    live['path'] = saved_row['path']
        check(live_root == frozen, 'DAX index changed between capture and execution')
    if kind == 'FORK':
        restore = _read(work / 'idax-config.json')['restore']
        check(Path(restore).samefile(published / 'idax.json'), 'restored wrong DAX snapshot')
        cloned, clone, stats = _bundle(work / 'idax-restored', fair)
        check(cloned == capture, 'changed snapshot in DAX restore')
        if saved:
            check(stats == dict(copies, clone=stats['clone']), 'changed upper copy receipts')
            result.update(clone=clone, copies=dict(clone=stats['clone'],
                                                  restore=_read(work / 'idax-upper-restore.json')))
        else:
            check(not stats, 'unexpected private upper on restore')
    return result


def upper_versions(work):
    """Read ext4 inode generations on the private upper, without keeping a GC lease."""
    native = work / 'native'
    upper = _read(native / 'image.json')['upper']
    result = {}
    for part in PARTS:
        path = Path(upper[part])
        check(_resolved(path.parent)[0] == native, 'upper outside native directory')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            check(stat.S_ISREG(st.st_mode) and st.st_mode & 0o222, 'not a writable upper')
            # FS_IOC_GETVERSION is _IOR('v', 1, long) on x86_64, returning a u32.
            generation = int.from_bytes(fcntl.ioctl(fd, 0x80087601, bytes(4)), 'little')
            result[part] = [st.st_dev, st.st_ino, generation]
        finally:
            os.close(fd)
    return result


def record_prior_upper(backend, sid, row):
    if {'version_mode', 'host_source'} & getattr(backend.session, 'target', {}).keys():
        row['prior_upper_versions'] = upper_versions(_work(backend, sid)[0])


def record_dax(backend, sid, snapshot, row):
    session = getattr(backend, 'session', None)
    if (getattr(session, 'target', {}).get('host_cache_policy') != ZERO_POLICY
            or session.profile['storage_mode'] != 'idax'):
        return
    work, command = _work(backend, sid)
    fair = session.target.get('fair', False) or session.profile.get('fair', False)
    row['dax'] = _collect(session.output, work, command, snapshot, row['kind'], fair=fair)
    _validate_event(row, session.profile['name'], fair=fair)
    if {'version_mode', 'host_source'} & session.target.keys():
        row['upper_versions'] = upper_versions(work)
    if 'version_mode' in session.target:
        from page_chain_audit import control
        vm = session.binding.resolve(sid)
        row['dax']['discard'] = control(Path('/proc', str(vm['pid']), 'cwd/idax.sock'),
                                         {'op': 'block-discard'})
        if session.target['version_trace'] and row['kind'] == 'SNAPSHOT':
            capture = row['dax']['capture']
            generation = capture['sealed_generation']
            traces = ['discard'] + (['migration'] if capture['compaction'] else [])
            row['mutation_trace'] = {}
            for name in traces:
                path = work / 'native' / f'{name}-{generation}.csv'
                check(path.resolve(strict=True) == path and path.is_file(), 'foreign trace')
                data = path.read_bytes()
                directory = Path(backend.output) / 'source-trace'
                with (directory / f"{row['snapshot_id']}.{name}").open('xb') as out:
                    out.write(data)
                row['mutation_trace'][name] = sha256(data).hexdigest()


def _count(value, minimum=0):
    return type(value) is int and value >= minimum


def _pair(identity):
    check(isinstance(identity, list) and len(identity) == 2
          and all(_count(v) for v in identity), 'invalid device/inode')
    return tuple(identity)


def _validate_shared(row, mapping):
    """Require one storage path and audit the exact resource rows committed by the guest."""
    data = row['dax']
    meta = data['capture']
    guest, ack = meta['guest_root'], data['guest_ack']
    tx, generation = meta['tx'], meta['generation']
    check(data['snapshot_id'] == row['snapshot_id'] == str(UUID(row['snapshot_id']))
          and str(UUID(tx)) == tx and data['command'] == 'native-serve-hybrid'
          and (meta['handoff_enabled'] or meta['installed_pages'] == 0)
          and guest['incremental_dax'] is mapping and guest['generation'] == generation,
          'wrong shared DAX snapshot, launcher, scope or handoff')
    check(all(r['ok'] is True and r['frozen'] is True and r['tx'] == tx
              for r in (guest['ack'], ack['restore']))
          and ack['status']['tx'] == tx and ack['status']['root_generation'] == generation
          and ack['status']['frozen'] is True and type(ack['status']['valid']) is bool
          and ack['thaw']['ok'] is True and ack['thaw']['frozen'] is False,
          'missing guest DAX commit or thaw acknowledgement')
    base = _pair(guest['base_identity'])
    sources = {s['slot']: s for s in meta['sources']}
    check(base == _pair(sources[0]['identity']), 'initial DAX base identity changed')
    bodies, nodes, indices, expected = set(), set(), set(), []
    for binding in meta['bindings']:
        slot, kind = binding['slot'], binding['kind']
        identity = _pair(binding['identity'])
        check(_count(slot) and slot < 256 and kind in (0, 1) and _count(binding['binding'])
              and binding['binding'] not in indices and _count(binding['generation'], 1)
              and _count(binding['length'], 1) and _count(binding['offset']),
              'invalid or duplicated DAX binding')
        indices.add(binding['binding'])
        resource = {k: v for k, v in binding.items() if k != 'identity'}
        if kind == 0:
            check(slot not in bodies and slot in sources
                  and identity == _pair(sources[slot]['identity'])
                  and binding['length'] == sources[slot]['bytes'], 'DAX body binding mismatch')
            bodies.add(slot)
            if not mapping and identity != base:
                resource = dict(kind=2, slot=slot, binding=0, generation=0, offset=0, length=0)
        else:
            check(slot not in nodes, 'duplicated DAX node slot')
            nodes.add(slot)
        expected.append(resource)
    index = meta['block_index']
    check(bodies == sources.keys() and len(nodes) == index['node_files']
          and guest['resources'] == expected, 'unexpected guest DAX mapping or unshared slot')
    compact = meta['compaction']
    copied = 0
    if compact is not None:
        copied = compact['copied_bytes']
        check(_count(copied) and _count(compact['read_bytes'])
              and compact['sources_after'] == len(sources) and 0 not in compact['plan']['selected'],
              'invalid DAX compaction')
    check(meta['payload_copy_bytes'] == 0 and index['build']['payload_copy_bytes'] == copied
          and _count(index['build']['written_bytes']) and _count(meta['freeze_start'])
          and _count(meta['freeze_end'], meta['freeze_start'])
          and generation == meta['sealed_generation'] + int(compact is not None),
          'unexpected payload copy or wrong native index generation')
    old = meta['previous_upper']
    previous = {_pair(old[key]['identity']) for key in PARTS}
    active = {_pair(data['active'][key]['identity']) for key in PARTS}
    check(len(previous) == 2 and (row['kind'] == 'FORK' or active.isdisjoint(previous))
          and all(_count(old[key]['bytes']) for key in PARTS)
          and _count(meta['sealed_bytes'], old['data']['bytes']),
          'native upper did not rotate')
    for source in sources.values():
        if source['identity'] == old['data']['identity']:
            check(source['bytes'] == meta['sealed_bytes'], 'sealed upper length changed')


def _validate_event(row, backend, *, fair=False):
    """The live VM can append data after thaw. Check frozen sizes at the copy boundary."""
    data, kind = row['dax'], row['kind']
    meta, copies = data['capture'], data['copies']
    incremental = fair or backend == IDAX
    sources = meta['sources']
    if 'base_installed_pages' in meta or 'incremental_installed_pages' in meta:
        a, b = meta['base_installed_pages'], meta['incremental_installed_pages']
        check(_count(a) and _count(b) and a + b == meta['installed_pages'], 'invalid handoff origin counts')
    check(meta['tx'] and _count(meta['generation']) and sources and sources[0]['slot'] == 0
          and _count(meta['installed_pages']) and _count(meta['native_checkpoint_ns'], 1)
          and _count(meta['handoff_ns']) and meta['incremental_seal'] is incremental
          and meta['handoff_enabled'] is (backend == IDAX) and meta['private_upper'] is (not incremental)
          and meta['private_upper_flushed'] is (not incremental), 'invalid DAX capture evidence')
    check(data['command'] in ('native-serve', 'native-serve-hybrid'), 'unknown DAX native launcher')
    if kind == 'FORK':
        check((data['command'] == 'native-serve-hybrid') is incremental, 'wrong DAX restore launcher')
    used = set()
    last_slot = -1
    for source in sources:
        ident = _pair(source['identity'])
        check(ident not in used and _count(source['live_bytes']) and _count(source['bytes'], 1)
              and _count(source['slot']) and source['slot'] > last_slot,
              'invalid DAX source')
        used.add(ident)
        last_slot = source['slot']
    for key in PARTS:
        active = _pair(data['active'][key]['identity'])
        check(active not in used, 'active upper inode is shared')
        used.add(active)
    if incremental:
        index = meta['block_index']
        check(not data['saved'] and not copies and 'clone' not in data and _count(meta['seal_ns'])
              and index['sources'] == len(sources) and index['generation'] == meta['generation'],
              'inconsistent incremental checkpoint')
        if fair:
            _validate_shared(row, backend != STATIC)
            check(meta.get('handoff_min_bytes', 0) == 0 and meta.get('handoff_deferred', False) is False,
                  'unexpected handoff threshold or deferral')
            if backend in (STATIC, DEMAND):
                check(meta['base_installed_pages'] == meta['incremental_installed_pages'] == 0
                      and all(meta['stages'][k] == 0 for k in ('ranges_calls', 'range_rows',
                                                              'handoff_calls', 'prepare_source_calls')),
                      'disabled capture attempted handoff')
        return
    first, second = PHASES[kind]
    check(len(sources) == 1 and meta['installed_pages'] == 0 and meta['block_index'] is None
          and meta['seal_ns'] is None and set(copies) == {first, second}
          and all(_count(c['elapsed_ns'], 1) for c in copies.values()), 'invalid static DAX snapshot')
    budget = row.get('create_ns' if kind == 'SNAPSHOT' else 'elapsed_ns')
    if budget is not None:
        check(sum(c['elapsed_ns'] for c in copies.values()) <= budget, 'impossible private upper duration')
    for key in PARTS:
        start, finish = copies[first][key], copies[second][key]
        saved = data['saved'][key]
        a, b = (_pair(data[name][key]['identity']) for name in ('active', 'saved'))
        mid = _pair(start['to'])
        check(b not in used and mid not in used and mid != b, 'private upper inodes overlap')
        used.update((mid, b))
        order = (a, b) if kind == 'SNAPSHOT' else (b, a)
        check((_pair(start['from']), _pair(finish['to'])) == order and mid == _pair(finish['from'])
              and _count(start['bytes']) and start['bytes'] == finish['bytes'] == saved['bytes'],
              'private upper copy chain or byte count mismatch')
        if kind == 'FORK':
            check(data['clone'][key] == dict(identity=list(mid), bytes=start['bytes']),
                  'private upper restore clone mismatch')


def _upper_ids(upper, versions):
    ids = {}
    for k in PARTS:
        pair = _pair(upper[k]['identity'])
        gen = None
        if versions is not None:
            dev, ino, gen = versions[k]
            check(pair == (dev, ino) and _count(gen) and gen < 2**32,
                  'wrong writable inode generation evidence')
        ids[pair] = gen
    check(len(ids) == len(PARTS), 'overlapping writable upper parts')
    return ids


def _check_upper_lifetimes(events, lifetimes):
    """An upper index can be reclaimed as soon as its own generation is sealed."""
    intervals = []
    by_vm = {}
    for event in events:
        if event['kind'] in PHASES:
            by_vm.setdefault(event['sandbox_id'], []).append(event)
    reused = 0
    for vm, rows in by_vm.items():
        start, stop = lifetimes.get(vm, (0, float('inf')))
        active, generations = None, []
        for e in rows:
            if e['kind'] == 'SNAPSHOT':
                ids = _upper_ids(e['dax']['capture']['previous_upper'], e.get('prior_upper_versions'))
                check(active is None or ids == active, 'changed writable generation before seal')
                generations.append((ids, e))
            active = _upper_ids(e['dax']['active'], e.get('upper_versions'))
        generations.append((active, {}))
        for identities, seal in generations:
            until = seal.get('end_ns', stop)
            for other, begin, end, occupied in intervals:
                if other != vm and until > begin and end > start:
                    for key in identities.keys() & occupied.keys():
                        a, b = identities[key], occupied[key]
                        check(a is not None and b is not None and a != b,
                              'writable native upper shared across VMs')
                        reused += 1
            intervals.append((vm, start, until, identities))
            start = seal.get('start_ns', start)
    return reused


def validate_dax(events, backend, *, fair=False):
    """Recheck retained evidence in dependency order, without accessing released snapshots."""
    totals = dict(installed_pages=0, new_sources=0, new_source_live_bytes=0,
                  snapshot_copy_bytes=0, snapshot_copy_ns=0, fork_copy_bytes=0, fork_copy_ns=0)
    if fair:
        totals.update(freeze_write_bytes=0, index_write_bytes=0, compact_read_bytes=0,
                      compact_copy_bytes=0)
    snapshots, previous, owners, lifetimes = {}, {}, {}, {}
    # A retired VM's inode may be reused by a later, independent branch.
    for row in events:
        for field, start, end in (('sandbox_id', ('START', 'FORK'), 'RETIRE'),
                                  ('snapshot_id', ('SNAPSHOT',), 'RELEASE')):
            if field in row and 'start_ns' in row and 'end_ns' in row:
                if row['kind'] in start:
                    lifetimes[row[field]] = [row['start_ns'], float('inf')]
                elif row['kind'] == end and row[field] in lifetimes:
                    lifetimes[row[field]][1] = row['end_ns']
    base = None
    for row in events:
        kind = row['kind']
        if backend not in NATIVE_BACKENDS or kind not in PHASES:
            check('dax' not in row, 'unexpected DAX evidence')
            continue
        _validate_event(row, backend, fair=fair)
        data, name, vm = row['dax'], row['snapshot_id'], row['sandbox_id']
        meta = data['capture']
        sources = {_pair(s['identity']): s['live_bytes'] for s in meta['sources']}
        if base is None:
            base = next(iter(sources))
        check(base in sources, 'DAX base changed')
        if kind == 'SNAPSHOT':
            check(name not in snapshots, 'duplicate DAX snapshot')
            snapshots[name] = row
            totals['installed_pages'] += meta['installed_pages']
            fresh = sources.keys() - previous.get(vm, {base})
            totals['new_sources'] += len(fresh)
            totals['new_source_live_bytes'] += sum(sources[ident] for ident in fresh)
            if fair:
                totals['freeze_write_bytes'] += meta['freeze_end'] - meta['freeze_start']
                totals['index_write_bytes'] += meta['block_index']['build']['written_bytes']
                if meta['compaction'] is not None:
                    totals['compact_read_bytes'] += meta['compaction']['read_bytes']
                    totals['compact_copy_bytes'] += meta['compaction']['copied_bytes']
                old = tuple(_pair(meta['previous_upper'][k]['identity']) for k in PARTS)
                if vm in owners:
                    old_generation, prior = owners[vm]
                    check(old == prior and meta['sealed_generation'] == old_generation + 1,
                          'upper or generation changed between DAX checkpoints')
                if not meta['compaction']:
                    check(fresh <= {old[0]}, 'new DAX source did not come from sealed upper')
        else:
            parent = snapshots[name]
            check(parent['dax']['capture'] == meta and parent['dax']['saved'] == data['saved']
                  and parent['checkpoint_id'] == row['checkpoint_id'] and vm not in previous,
                  'DAX restore does not match parent')
        previous[vm] = set(sources)
        if fair:
            pair = tuple(_pair(data['active'][k]['identity']) for k in PARTS)
            owners[vm] = (meta['generation'], pair)
        elif backend == STATIC:
            for owner, files in ((vm, data['active']), (name, data['saved'])):
                pair = tuple(_pair(files[k]['identity']) for k in PARTS)
                check(owners.setdefault(owner, pair) == pair, 'private upper identity changed')
                start, end = lifetimes.get(owner, (0, float('inf')))
                for other, identities in owners.items():
                    if other != owner and not set(pair).isdisjoint(identities):
                        begin, stop = lifetimes.get(other, (0, float('inf')))
                        check(end <= begin or stop <= start, 'private upper shared across VMs')
            for phase in data['copies'].values():
                totals[kind.lower() + '_copy_bytes'] += sum(phase[key]['bytes'] for key in PARTS)
                totals[kind.lower() + '_copy_ns'] += phase['elapsed_ns']
    if fair and backend in NATIVE_BACKENDS:
        reused = _check_upper_lifetimes(events, lifetimes)
        if any('upper_versions' in e for e in events):
            totals['upper_inode_reuse'] = reused
    return totals
