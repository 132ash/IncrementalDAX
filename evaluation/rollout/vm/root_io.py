"""Audit each active root's payload descriptors, including post-seal aliases."""
import json
import os
import re
from pathlib import Path

from .evidence import checked_body_io


def payloads(session, work, native):
    directory = work / ('native' if native else 'overlaybd')
    image = json.loads((directory / 'image.json').read_text())
    if native:
        root = json.loads((directory / image['nativeIndex']).read_text())
        lowers = [source['path'] for source in root['sources'] if source]
    else:
        lowers = [layer['file'] for layer in image['lowers']]
        if image['upper']['mode'] != 'hybridLogStructured':
            raise ValueError('wrong active OverlayBD upper mode')
    sources = []
    for role, name in [('upper', image['upper']['data']), *(('lower', s) for s in lowers)]:
        if not name or '://' in name:
            raise ValueError('missing local body in active root metadata')
        # Normalize before traversing the service symlink, like the runtime loader.
        path = Path(os.path.normpath(directory / name))
        if not path.exists() and not Path(name).is_absolute():
            alias = session.short_path / directory.relative_to(session.output)
            path = Path(os.path.normpath(alias / name))
        path = path.resolve(strict=True)
        if not path.is_relative_to(session.output) or not path.is_file():
            raise ValueError('root payload outside the owned session: ' + str(path))
        rotated = native and re.fullmatch(r'upper-[0-9]+-[0-9a-f-]{36}\.data', path.name)
        if role == 'upper' and (path.parent != directory or not (rotated or path.name == 'upper.data')):
            raise ValueError('unexpected active root upper')
        info = path.stat()
        sources.append(dict(role=role, path=str(path), device=info.st_dev, inode=info.st_ino))
    return sources


def descriptors(pid, sources):
    """Match all open descriptions of each root payload by (st_dev, st_ino)."""
    proc = Path('/proc', str(pid))
    rows = []
    required = {(item['device'], item['inode']): item for item in sources}
    for fd in (proc/'fd').iterdir():
        try:
            info = fd.stat()
            key = info.st_dev, info.st_ino
            if key not in required:
                continue
            flags = next(int(line.split()[1], 8) for line in (proc/'fdinfo'/fd.name).read_text().splitlines()
                         if line.startswith('flags:'))
            alias = os.readlink(fd)
            current = fd.stat()
            if (current.st_dev, current.st_ino) != key:
                raise ValueError('root descriptor changed during observation')
            rows.append(dict(pid=int(pid), fd=int(fd.name), file=Path(alias).name, alias=alias,
                             role=required[key]['role'], flags=flags, direct=bool(flags & os.O_DIRECT),
                             device=key[0], inode=key[1]))
        except FileNotFoundError:
            continue
    return rows


def check_root_io(record, profile):
    sources = record['root_sources']
    rows = record['body_io_fds']
    expected = {(s['device'], s['inode'], s['role']) for s in sources}
    observed = {(r['device'], r['inode'], r['role']) for r in rows}
    if (sum(s['role'] == 'upper' for s in sources) != 1 or expected != observed or
            len({(s[0], s[1]) for s in expected}) != len(expected) or
            any(r['pid'] != record['storage_pid'] or r['direct'] is not bool(r['flags'] & os.O_DIRECT)
                or not r['direct'] for r in rows)):
        raise ValueError(f'incomplete or buffered active root: missing={expected-observed}, '
                         f'buffered={[r["alias"] for r in rows if not r["direct"]]}')
    return checked_body_io(rows, profile)


def inspect_root(session, work, storage_pid, native):
    sources = payloads(session, work, native)
    record = dict(storage_pid=storage_pid, root_sources=sources,
                  body_io_fds=descriptors(storage_pid, sources))
    try:
        record.update(check_root_io(record, session.profile))
    except ValueError:
        (session.output/f'root-io-failure-{work.name}.json').write_text(json.dumps(record, indent=2))
        raise
    return record


def after_seal(backend, sid):
    session = backend.session
    vm, = [v for v in backend.vm_evidence if v['sandbox_id'] == backend.sandbox_ids[sid]]
    pid = vm['storage_pid']
    if not session.binding.owned(pid) or session.binding.resolve(sid)['pid'] != vm['pid']:
        raise ValueError('lost root owner during checkpoint')
    work = Path('/proc', str(vm['pid']), 'cwd').resolve(strict=True)
    if not work.is_relative_to(session.output):
        raise ValueError('unowned working directory')
    if not vm['broker']:
        work = session.output/'service/sandboxes'/sid
    return inspect_root(session, work, pid, vm['broker'])


def audit_root_io(result, *, require_ram=False):
    from ..replay import physical_events
    from .ram import audit_ram
    profile, evidence = result['backend_profile'], result['evidence']
    vms = {r['sandbox_id']: r for r in evidence['vms']}
    if profile['build_flavor'] == 'upstream':
        daemon = evidence['services']['uvm-ublk-daemon']
        if (daemon['root_io_engine'] != 2 or daemon['upper_direct_io'] is not True
                or Path(daemon['root_config']) != Path(result['runtime'])/'service/overlaybd/overlaybd-global.json'
                or any(v['storage_pid'] != daemon['pid'] for v in vms.values())):
            raise ValueError('wrong root daemon config or PID')
    for vm in vms.values():
        check_root_io(vm, profile)
    events = physical_events(result['events'])
    if require_ram or any('ram_backing' in e or 'ram_layers' in e for e in events):
        audit_ram(events, vms, bpo=result.get('mode') == 'bpo')
    for event in events:
        if event['kind'] == 'SNAPSHOT':
            seal = event['post_seal_io']
            if seal['storage_pid'] != vms[event['sandbox_id']]['storage_pid']:
                raise ValueError('checkpoint storage owner mismatch')
            check_root_io(seal, profile)
        if 'dax' in event:
            evidence = event['dax']
            record = event['post_seal_io'] if event['kind'] == 'SNAPSHOT' else vms[event['sandbox_id']]
            bodies = record['root_sources']
            active = [evidence['active']['data']['identity']]
            active.extend(s['identity'] for s in evidence['capture']['sources'])
            if [[s['device'], s['inode']] for s in bodies] != active:
                raise ValueError('active storage descriptors differ from committed DAX root')
