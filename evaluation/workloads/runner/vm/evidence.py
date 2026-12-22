"""Check running services, VMMs and root disk descriptors against the selected build."""
import json
import os
from pathlib import Path
import re

from .host_source import ram_policy
from .upstream_io import verify_daemon, verify_ram_daemon


def observe_service(session):
    """Record only known binary names and arguments, excluding credentials."""
    seen = {}
    files = session.target['artifacts']
    ram = ram_policy(session.target, session.profile)
    for pid in (session.cgroup/'cgroup.procs').read_text().split():
        proc = Path('/proc', pid)
        try:
            name = (proc/'comm').read_text().strip()
            if name not in ('server', 'uvm-ublk-daemon'):
                continue
            args = (proc/'cmdline').read_bytes().decode().rstrip('\0').split('\0')
            if not (proc/'exe').samefile(files[name]) or not session.binding.owned(pid):
                raise ValueError('service executable identity mismatch: ' + name)
            if Path(args[args.index('--config')+1]).resolve() != session.output/'service.toml':
                raise ValueError('service config path mismatch')
            if name == 'server':
                flags = {kv.split('=', 1)[0]: kv.split('=', 1)[1]
                         for kv in (proc/'environ').read_bytes().decode().split('\0') if kv.startswith('IDAX_')}
                if flags != {k:v for k,v in session.env.items() if k.startswith('IDAX_')}:
                    raise ValueError('service environment mismatch')
            seen[name] = dict(executable=files[name], pid=int(pid), config=args[args.index('--config')+1])
            if name == 'server':
                seen[name]['env'] = flags
            if name == 'uvm-ublk-daemon' and ram:
                seen[name].update(verify_ram_daemon(args, session.output, ram))
            if name == 'uvm-ublk-daemon' and session.profile['build_flavor'] == 'upstream':
                seen[name]['root_io_engine'] = verify_daemon(args, session.output, session.profile['lower_direct_io'])
                if session.profile.get('fair'):
                    path = Path(args[args.index('--global-config')+1]).resolve(strict=True)
                    value = json.loads(path.read_bytes())
                    if value['upperDirectIo'] is not True:
                        raise ValueError('root upper direct I/O disabled')
                    seen[name].update(root_config=str(path), upper_direct_io=value['upperDirectIo'])
        except FileNotFoundError:
            continue
    if set(seen) != {'server', 'uvm-ublk-daemon'}:
        raise ValueError('missing owned AgentENV service or ublk daemon')
    return seen


def managed_layer(path):
    return (path.parent.name == 'managed-layers' and
            re.fullmatch(r'sha256_[a-f0-9]{64}\.overlaybd\.commit', path.name) is not None)


def file_identity(info):
    return os.major(info.st_dev), os.minor(info.st_dev), info.st_ino


def native_layers(work):
    """Restores alias sealed data. Only nativeIndex sources are disk payloads."""
    directory = work / 'native'
    image = json.loads((directory / 'image.json').read_text())
    root = json.loads((directory / image['nativeIndex']).read_text())
    return {file_identity(Path(source['path']).stat())
            for source in root['sources'] if source is not None}


def body_io(pid, work, layers=None, *, native=False):
    """Read only flags of backing payloads. Index and RAM descriptors are separate."""
    proc = Path('/proc', str(pid))
    rows = []
    observed = set()
    for fd in (proc/'fd').iterdir():
        try:
            path = Path(os.readlink(fd))
            name = path.name
            layer = None
            if native and path != work/'native/upper.data':
                layer = file_identity(fd.stat())
                if layer not in layers:
                    continue
            elif name == 'upper.data':
                if path.parent not in (work/'overlaybd', work/'native'):
                    continue
            elif layers is not None:
                if name != 'overlaybd.commit' and not managed_layer(path):
                    continue
                layer = file_identity(fd.stat())
                if layer not in layers:
                    continue
                name = 'overlaybd.commit'
            elif name != 'overlaybd.commit' or 'image-cache' not in path.parts:
                continue
            flags = next(line.split()[1] for line in (proc/'fdinfo'/fd.name).read_text().splitlines()
                         if line.startswith('flags:'))
            role = 'upper' if layer is None and name == 'upper.data' else 'lower'
            rows.append(dict(pid=int(pid), file=name, role=role, direct=bool(int(flags, 8) & os.O_DIRECT)))
            if layer is not None:
                observed.add(layer)
        except FileNotFoundError:
            continue
    if layers is not None and (not layers or observed != layers):
        raise ValueError('missing root layer descriptors')
    return rows


def checked_body_io(rows, profile):
    """The upper and lower switches are independent."""
    evidence = {}
    for role in ('lower', 'upper'):
        key = role + '_direct_io'
        values = [r['direct'] for r in rows if r['role'] == role]
        if not values or any(flag is not profile[key] for flag in values):
            raise ValueError('missing or inconsistent root I/O evidence for ' + role)
        evidence[key] = values[0]
    evidence['body_direct_io'] = evidence['lower_direct_io'] and evidence['upper_direct_io']
    return evidence


def image_layers(session, work):
    """Identify the sealed lower files of this root, excluding RAM and sibling images."""
    directory = work / 'overlaybd'
    config = json.loads((directory / 'image.json').read_text())
    # AgentENV writes relative names against the short service path. Collapse
    # '..' lexically there before resolving its symlink to the long work path.
    alias = session.short_path / directory.relative_to(session.output)
    cache = session.output / 'service/image-cache'
    managed = session.output / 'service/snapshot-store/repository/managed-layers'
    layers = set()
    for entry in config['lowers']:
        path = Path(os.path.normpath(alias / entry.get('file', '')))
        if path.name != 'overlaybd.commit' and not managed_layer(path):
            continue
        path = path.resolve(strict=True)
        if not (path.is_relative_to(cache) or (path.parent == managed and managed_layer(path))):
            raise ValueError('unexpected OverlayBD root layer location')
        info = path.stat()
        if info.st_mode & 0o222:
            raise ValueError('prepared image layer is writable')
        layers.add(file_identity(info))
    return layers


def observe_vm(session, vm, fc, services, *, cold, sid=None):
    """Bind an owned VMM to its active rootfs, independently of RAM snapshot storage."""
    target = session.target
    files = target['artifacts']
    profile = session.profile
    proc = Path('/proc', str(vm['pid']))
    work = (proc/'cwd').resolve(strict=True)
    if not work.is_relative_to(session.output) or not (proc/'exe').samefile(files['firecracker']):
        raise ValueError('Firecracker executable or working directory mismatch')
    drives = {d['drive_id']: d for d in fc['drives']}
    root = drives['user_rootfs']
    if profile['build_flavor']=='integrated' and root.get('cache_type')!='Writeback':
        raise ValueError('integrated user_rootfs requires Firecracker Writeback')
    device = (work/root['path_on_host']).resolve(strict=True)
    if root['is_read_only'] or not device.is_block_device() or not device.name.startswith('ublkb'):
        raise ValueError('unexpected user rootfs device')
    tools = (work/drives['rootfs']['path_on_host']).resolve(strict=True)
    if not drives['rootfs']['is_read_only'] or not tools.samefile(files['tools']):
        raise ValueError('unexpected tools drive')
    kernel = (fc.get('boot-source') or {}).get('kernel_image_path')
    if (kernel and not Path(kernel).samefile(files['kernel'])) or (cold and not kernel):
        raise ValueError('Firecracker guest kernel differs from build')
    native = work/'native'
    broker = (work/'idax-broker.sock').is_socket()
    mode = profile['storage_mode']
    if broker != (mode == 'idax'):
        raise ValueError('rootfs broker state differs from backend')
    if broker:
        config = json.loads((work/'idax-config.json').read_text())
        if config['native'] != files['idax-native'] or not Path(config['cache']).samefile(session.output/'native-cache'):
            raise ValueError('wrong IDAX native backing or broker')
        if not Path(json.loads((native/'ublk.json').read_text())['device']).samefile(device):
            raise ValueError('IDAX broker does not own root disk')
        for pid in (session.cgroup/'cgroup.procs').read_text().split():
            child = Path('/proc', pid)
            try:
                if (child/'comm').read_text().strip() != 'idax-native':
                    continue
                argv = (child/'cmdline').read_bytes().decode().split('\0')
                if argv[1].startswith('native-serve') and Path(argv[2]).samefile(native):
                    if not (child/'exe').samefile(files['idax-native']):
                        raise ValueError('native executable differs from manifest')
                    storage_pid = int(pid)
                    break
            except FileNotFoundError:
                continue
        else:
            raise ValueError('IDAX runtime missing')
    else:
        if profile.get('fair'):
            work = session.output/'service/sandboxes'/sid
        if (work/'idax-config.json').exists() or not (work/'overlaybd').is_dir():
            raise ValueError('expected OverlayBD-backed user disk')
        storage_pid = services['uvm-ublk-daemon']['pid']
    # The preparation service still owns writable commits. After sealing,
    # distinguish actual root lowers from RAM snapshots in the same daemon.
    if profile.get('fair'):
        from .root_io import inspect_root
        evidence = inspect_root(session, work, storage_pid, broker)
    else:
        layers = native_layers(work) if broker else (image_layers(session, work) if session.purpose == 'eval' else None)
        rows = body_io(storage_pid, work, layers, native=broker)
        evidence = dict(storage_pid=storage_pid, body_io_fds=rows, **checked_body_io(rows, profile))
    return dict(pid=vm['pid'], device=str(device), backing=mode, broker=broker,
                kernel=kernel or 'inherited', tools=str(tools),
                vmm_direct=root.get('direct', 'unknown'), vmm_cache=root.get('cache_type','unknown'),
                free_page_reporting=(fc.get('balloon') or {}).get('free_page_reporting','unknown'), **evidence)
