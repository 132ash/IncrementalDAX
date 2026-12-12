"""Build-bound AgentENV operations shared by collection and replay."""
import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid
from .backends import get_profile, IO_DIAGNOSTICS, MAIN_BACKENDS, OVERLAYBD_RESIDENT, UPSTREAM
from .shell import ShellTransport

SANDBOX = Path(__file__).resolve().parents[2] / 'IDAX_sandbox'
IMAGE_CACHE = Path(__file__).resolve().parents[1] / 'AgentSandboxBench/.artifacts/prepared-caches'


def _volume(path):
    """Identify the mount that will contain a new backend directory without creating it."""
    parent = path.resolve()
    while not parent.exists():
        parent = parent.parent
    if not parent.is_dir():
        raise ValueError(f'storage parent is not a directory: {parent}')
    raw = subprocess.check_output(['findmnt', '--json', '--target', parent,
                                   '--output', 'ID,MAJ:MIN,FSTYPE'], text=True, env={'LC_ALL': 'C'})
    mount, = json.loads(raw)['filesystems']
    return mount['id'], dict(device=mount['maj:min'], filesystem=mount['fstype'])


def storage_layout(backend, target):
    """Check hardlink compatibility before image conversion or service startup."""
    default = Path(target.get('idax_root', SANDBOX)) / 'runtime'
    runtime = Path(target.get('runtime_root', default)).resolve()
    cache = Path(target.get('image_cache_root', IMAGE_CACHE)).resolve()
    run_mount, run_info = _volume(runtime / backend)
    cache_mount, cache_info = _volume(cache / backend)
    # Bind mounts may share st_dev but still reject link(2) with EXDEV.
    if run_mount != cache_mount or run_info != cache_info:
        raise ValueError('runtime_root and image_cache_root must share one filesystem and mount for hardlinks')
    storage = dict(runtime=run_info, image_cache=cache_info)
    if 'storage' in target and target['storage'] != storage:
        raise ValueError('runtime or image cache device changed after planning')
    return dict(runtime_root=str(runtime), image_cache_root=str(cache), storage=storage,
                default_storage=runtime == default.resolve() and cache == IMAGE_CACHE.resolve())


def resolve_target(backend, target):
    """Never complete a partial manifest from another tree."""
    from IDAX_sandbox.scripts.configure import load_manifest
    flavor = get_profile(backend)['build_flavor']
    root = Path(target.get('idax_root', SANDBOX)).resolve(strict=True)
    path = root / 'build' / flavor / 'build-manifest.json'
    manifest = load_manifest(path, flavor)
    if target.get('backend', backend) != backend or target.get('build_id', manifest['build_id']) != manifest['build_id']:
        raise ValueError('target belongs to a different backend or build')
    if target.get('service_template'):
        raise ValueError('manifest runs do not accept external service templates')
    paths = {k: str(path.parent / v['path']) for k, v in manifest['artifacts'].items()}
    for key, name in [('server', 'server'), ('cli', 'aenv')]:
        if key in target and Path(target[key]).resolve() != Path(paths[name]):
            raise ValueError('binary override differs from manifest: ' + key)
    kernel = dict(guest_kernel_path=paths['kernel'], expected_release_prefix=manifest['expected_release_prefix'],
                  sha256=manifest['artifacts']['kernel']['sha256'],
                  damon_supported=flavor == 'integrated', asb_pagecache_supported=False)
    result = dict(target, backend=backend, build_id=manifest['build_id'], build_flavor=flavor,
                  manifest_path=str(path), artifacts=paths, idax_root=str(root), envd_version=manifest['envd_version'],
                  kernel_profile=kernel, tools_version=manifest['tools_version'],
                  server=paths['server'], cli=paths['aenv'])
    result.update(storage_layout(backend, result))
    result.setdefault('drop_host_caches', False)
    for key in ('guest_census_helper', 'guest_census_kernel_sha256'):
        result.pop(key, None)
    return result


def validate_profile(profile):
    expected = get_profile(profile['name'])
    if any(expected[k] != profile[k] for k in ('build_flavor', 'storage_mode', 'ksm', 'damon',
                                               'body_direct_io', 'durable_flush')):
        raise ValueError('backend profile mismatch')
    if profile['name'] in MAIN_BACKENDS and profile['env'] != expected['env']:
        raise ValueError('main backend environment differs from profile')
    if profile['name'] in IO_DIAGNOSTICS and profile != expected:
        raise ValueError('I/O diagnostic differs from profile')


def service_environment(profile, port, token, credentials_root, home):
    allowed = ('PATH', 'LANG', 'LC_ALL', 'HOME', 'TMPDIR', 'RUST_LOG', 'TZ')
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.update(API_ADDR=f'127.0.0.1:{port}', AENV_API_KEY=token, XDG_CONFIG_HOME=str(credentials_root))
    if profile['name'] != UPSTREAM:
        env.update(profile['env'])
        env.update(IDAX_IMAGE_GC='on', IDAX_GC_TRACE=str(Path(home)/'native-gc-trace.jsonl'))
    elif profile['env']:
        raise ValueError('upstream AgentENV requires an unmodified environment')
    return env


class AgentEnvRuntime:
    """Native handles are scoped to one service. No shell state is reconstructed."""
    def __init__(self, session):
        self.session = session
        self.cli = session.target.get('cli', str(Path(session.target['idax_root'])/'build/cargo/release/aenv'))
        self.live = {}
        self.snapshots = {}
        self.lifecycle = []
        self.max_live = 0
        self.shell = ShellTransport(session.url) if session.target.get('persistent_shell') else None
        self._dependencies = {}
        self._restoring = set()
        self._releasing = set()
        self._capturing = set()
        self.sandbox_ids = {}
        self.cli_observed = False

    async def command(self,*args,check=True,timeout=1800):
        process=await asyncio.create_subprocess_exec(self.cli,*map(str,args),env=self.session.env,
            stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        try:
            if args[0]=='start' and self.shell and not self.cli_observed:
                if not Path('/proc',str(process.pid),'exe').samefile(self.cli):
                    raise ValueError('running aenv differs from build manifest')
                self.cli_observed=True
            stdout,stderr=await asyncio.wait_for(process.communicate(),timeout)
        except BaseException:
            if process.returncode is None:process.kill()
            await process.wait();raise
        result=dict(exit_code=process.returncode,stdout=stdout.decode(errors='replace'),stderr=stderr.decode(errors='replace'))
        if check and process.returncode:raise RuntimeError('aenv '+str(args[0])+' failed: '+result['stderr'][-2000:])
        return result

    def _register(self, response, workload):
        sid = response['stdout'].strip()
        uuid.UUID(sid)
        if sid in self.live:
            raise ValueError('duplicate sandbox handle')
        self.sandbox_ids[sid] = 'vm-%06d' % (len(self.sandbox_ids)+1) if self.shell else sid
        self.live[sid] = workload
        self.max_live = max(self.max_live, len(self.live))
        return sid

    async def start(self, reference, workload):
        spec = workload['spec']
        start = time.monotonic_ns()
        result = await self.command('start', '--cold', '-d', '--timeout', '14400',
                                    '--cpu', spec.get('vcpu', 2), '--memory', spec['memory_mib'], reference)
        sid = self._register(result, workload)
        self.lifecycle.append(dict(operation='start', start_request_ns=time.monotonic_ns() - start))
        return sid

    async def exec(self, sid, step):
        if sid not in self.live or self.shell is None:
            raise ValueError('no owned Bash session')
        if sid in self._capturing:
            raise RuntimeError('snapshot in progress')
        return await self.shell.exec(sid, step)

    async def snapshot(self, sid):
        if sid not in self.live:
            raise ValueError('snapshot outside owned sandbox')
        if self.shell and sid not in self.shell.endpoints:
            raise RuntimeError('cannot snapshot an indeterminate shell')
        if sid in self._capturing or (self.shell and self.shell.locks[sid].locked()):
            raise RuntimeError('cannot snapshot an active foreground operation')
        start = time.monotonic_ns()
        self._capturing.add(sid)
        try:
            value = await self.command('snapshot', 'create', sid)
        finally:
            self._capturing.remove(sid)
        self.lifecycle.append(dict(operation='snapshot', commit_ns=time.monotonic_ns() - start))
        match = re.search(r'^Created snapshot (\S+)', value['stdout'], re.MULTILINE)
        if not match:
            raise ValueError('snapshot ID missing from CLI response')
        snap = match[1]
        if snap in self.snapshots:
            raise ValueError('duplicate snapshot handle')
        self.snapshots[snap] = self.live[sid]
        if self.shell:
            self.shell.snapshot(sid, snap)
        return snap

    async def fork(self, snapshot):
        if snapshot not in self.snapshots or snapshot in self._releasing:
            raise ValueError('fork outside owned snapshot')
        restore_id = (snapshot, object())
        self._restoring.add(restore_id)
        try:
            start = time.monotonic_ns()
            value = await self.command('start', '-d', '--timeout', '14400', snapshot)
            sid = self._register(value, self.snapshots[snapshot])
            self._dependencies[sid] = snapshot
            ready = time.monotonic_ns()
            if self.shell:
                try:
                    await self.shell.restore(snapshot, sid, self.live[sid])
                except BaseException:
                    await self.retire(sid)
                    raise
            self.lifecycle.append(dict(operation='fork', restore_request_ns=ready - start,
                                       reconnect_ns=time.monotonic_ns() - ready,
                                       executable_ready_ns=time.monotonic_ns() - start))
            return sid
        finally:
            self._restoring.remove(restore_id)

    async def retire(self, sid):
        if sid not in self.live:
            raise ValueError('delete outside owned sandbox')
        await self.command('rm', sid)
        del self.live[sid]
        self._dependencies.pop(sid, None)
        if self.shell:
            self.shell.retire(sid)

    async def release(self, snapshot):
        if snapshot not in self.snapshots or snapshot in self._releasing:
            raise ValueError('delete outside owned snapshot')
        if self.shell and (snapshot in self._dependencies.values() or
                           any(key == snapshot for key, _ in self._restoring)):
            raise ValueError('snapshot still has dependent restores')
        self._releasing.add(snapshot)
        try:
            await self.command('template', 'delete', snapshot)
            del self.snapshots[snapshot]
            if self.shell:
                self.shell.snapshots.pop(snapshot, None)
        finally:
            self._releasing.remove(snapshot)


def observe_service(session):
    """Record only known binary names and arguments, excluding credentials."""
    seen = {}
    files = session.target['artifacts']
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
            elif session.profile['name'] == OVERLAYBD_RESIDENT:
                if b'IDAX_RESIDENT_READS=1' not in (proc/'environ').read_bytes().split(b'\0'):
                    raise ValueError('ublk daemon did not enable resident reads')
            seen[name] = dict(executable=files[name], pid=int(pid), config=args[args.index('--config')+1])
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


def body_io(pid, work, layers=None):
    """Read only flags of backing payloads. Index and RAM descriptors are separate."""
    proc = Path('/proc', str(pid))
    rows = []
    observed = set()
    for fd in (proc/'fd').iterdir():
        try:
            path = Path(os.readlink(fd))
            name = path.name
            layer = None
            if name == 'upper.data':
                if path.parent not in (work/'overlaybd', work/'native'):
                    continue
            elif layers is not None:
                if name != 'overlaybd.commit' and not managed_layer(path):
                    continue
                layer = file_identity(fd.stat())
                if layer not in layers:
                    continue
                name = 'overlaybd.commit'
            elif name != 'base.data' and (name != 'overlaybd.commit' or 'image-cache' not in path.parts):
                continue
            flags = next(line.split()[1] for line in (proc/'fdinfo'/fd.name).read_text().splitlines()
                         if line.startswith('flags:'))
            rows.append(dict(pid=int(pid), file=name, direct=bool(int(flags, 8) & os.O_DIRECT)))
            if layer is not None:
                observed.add(layer)
        except FileNotFoundError:
            continue
    if layers is not None and (not layers or observed != layers):
        raise ValueError('missing OverlayBD root layer descriptors')
    return rows


def checked_body_io(rows, required):
    """The buffered diagnostic needs positive evidence for every observed payload FD."""
    if required is False and (not rows or any(row.get('direct') is not False for row in rows)):
        raise ValueError('expected buffered I/O on all observed backing files')
    direct = all(row.get('direct') is True for row in rows) if rows else 'unknown'
    if required is True and direct is not True:
        raise ValueError('integrated backing lacks direct I/O')
    return direct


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
            raise ValueError('resident image layer is writable')
        layers.add(file_identity(info))
    return layers


def resident_mappings(maps, layers):
    """A daemon can serve several images. Count shared mappings of this root only."""
    count = 0
    for line in maps.splitlines():
        if not line.endswith('overlaybd.commit'):
            continue
        _, mode, _, device, inode, name = line.split(maxsplit=5)
        path = Path(name)
        if not managed_layer(path) and not (path.name == 'overlaybd.commit' and 'image-cache' in path.parts):
            continue
        major, minor = device.split(':')
        if mode == 'r--s' and (int(major, 16), int(minor, 16), int(inode)) in layers:
            count += 1
    if not count:
        raise ValueError('no read-only shared OverlayBD mapping for resident reads')
    return count


def observe_vm(session, vm, fc, services, *, cold):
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
        if (work/'idax-config.json').exists() or not (work/'overlaybd').is_dir():
            raise ValueError('expected OverlayBD-backed user disk')
        storage_pid = services['uvm-ublk-daemon']['pid']
    # The preparation service still owns writable commits. After sealing,
    # distinguish actual root lowers from RAM snapshots in the same daemon.
    layers = (image_layers(session, work)
              if profile['name'] in IO_DIAGNOSTICS and session.purpose == 'eval' else None)
    rows = body_io(storage_pid, work, layers)
    direct = checked_body_io(rows, profile['body_direct_io'])
    if profile['name'] in IO_DIAGNOSTICS and not any(r['file'] == 'upper.data' for r in rows):
        raise ValueError('missing active OverlayBD upper descriptor')
    evidence = {}
    if profile['name'] == OVERLAYBD_RESIDENT and layers is not None:
        # This attests eligibility, not a hit count. Never classify the
        # hybrid path as pure direct I/O from fd flags alone.
        mappings = (Path('/proc', str(storage_pid))/'maps').read_text()
        evidence.update(resident_mappings=resident_mappings(mappings, layers))
    return dict(pid=vm['pid'], storage_pid=storage_pid, device=str(device), backing=mode, broker=broker,
                kernel=kernel or 'inherited', tools=str(tools), body_io_fds=rows, body_direct_io=direct,
                vmm_direct=root.get('direct', 'unknown'), vmm_cache=root.get('cache_type','unknown'),
                free_page_reporting=(fc.get('balloon') or {}).get('free_page_reporting','unknown'), **evidence)
