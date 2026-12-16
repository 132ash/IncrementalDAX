"""Owned AgentENV/IDAX service and CLI adapter for the common rollout engine."""
import asyncio
from contextlib import contextmanager,asynccontextmanager
import contextvars
import functools
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import tarfile
import time
import tomllib
import traceback
import urllib.request
import uuid

from backend_profiles import get_profile, ksm_lease, legacy_profile, parameter_lease
from evaluation.rollout.backends import A_DEFAULTS, GUEST_LIMITS, UPSTREAM, ZERO_POLICY, a_options, ablation_policy
from evaluation.rollout.runtime import (IMAGE_CACHE, AgentEnvRuntime, resolve_target, service_environment, validate_profile,
                                       observe_service, observe_vm)
from evaluation.rollout.vm.transport import offline
from evaluation.rollout.vm.flush_audit import audit as audit_flush, confirmed as confirmed_flush, observed as observed_flush
from experiment_disk_guard import RESERVE_BYTES, writer_lock
from host_sandbox_monitor import Binding, CgroupMonitor, UnixHTTP, identity
from kernel_capabilities import load_kernel_profile,verify_kernel_artifact,verify_census_helper
from monitor_profiles import MonitorPolicy, collect_audit
from rollout_engine import RolloutEngine
from prepared_image_cache import (cache_key, conversion_backend, image_reference, seal_cache, validate_cache, validate_payload,
                                  install_cache, backing_residency, validate_installed)
from zero_residency import audit_zero_residency, check_zero_residency, image_manifest


def write_json(path,value):
    path=Path(path);temporary=path.with_suffix(path.suffix+'.pending')
    with temporary.open('w') as stream:
        json.dump(value,stream,indent=2);stream.write('\n');stream.flush();os.fsync(stream.fileno())
    temporary.replace(path)


def ublk_diskseq(device):
    """Read the kernel disk generation without opening the block device."""
    path = Path(device)
    if not re.fullmatch(r'/dev/ublkb[0-9]+', str(path)):
        return None
    try:
        node = path.lstat()
        if not stat.S_ISBLK(node.st_mode):
            return None
        entry = Path('/sys/block') / path.name
        if (entry / 'dev').read_text().strip() != f'{os.major(node.st_rdev)}:{os.minor(node.st_rdev)}':
            return None
        value = (entry / 'diskseq').read_text().strip()
        if value.isascii() and value.isdecimal() and 0 < int(value) < 2**64:
            return int(value)
    except (OSError, ValueError):
        pass
    return None


def ublk_cleanup(backend, paths=()):
    """A surviving name is a leak unless it differs from every observed generation."""
    remaining, reused = [], []
    generations = getattr(backend, 'owned_diskseq', {})
    for device in sorted(set(paths).union(getattr(backend, 'owned_devices', ()))):
        try:
            Path(device).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            remaining.append(device)
            continue
        owned = generations.get(device)
        if owned and None not in owned:
            current = ublk_diskseq(device)
            if current is not None and current not in owned:
                reused.append(dict(device=device, owned_diskseq=sorted(owned), current_diskseq=current))
                continue
        remaining.append(device)
    return dict(ublk=remaining, ublk_reused=reused)


async def owned_blocking(function,*args,**kwargs):
    """Cancellation must join owned probes/collectors before lifecycle cleanup."""
    task=asyncio.create_task(asyncio.to_thread(function,*args,**kwargs))
    try:return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.shield(task)
        raise


async def joined_gather(coroutines):
    """Join all owned guest operations before propagating an individual error."""
    results=await asyncio.gather(*coroutines,return_exceptions=True)
    for result in results:
        if isinstance(result,BaseException):raise result
    return results


async def within_disk_reserve(operation, paths, phase):
    """Watch both output and VM storage during conversion as well as replay."""
    task=asyncio.create_task(operation)
    try:
        while not task.done():
            for path in paths:
                if shutil.disk_usage(path).free<=RESERVE_BYTES:
                    raise RuntimeError(f'20 GiB host reserve reached during {phase} on {path}')
            await asyncio.wait({task},timeout=.25)
        return await task
    finally:
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)


def toml_text(value, prefix=''):
    lines=[]
    if prefix:lines.append('['+prefix+']')
    for key,item in value.items():
        if not isinstance(item,dict):lines.append(key+' = '+json.dumps(item))
    for key,item in value.items():
        if isinstance(item,dict):lines.append(toml_text(item,prefix+'.'+key if prefix else key))
    return '\n'.join(lines)+'\n'


def registry_environment(target):
    """Explicit registry transport settings also survive sudo's clean environment."""
    path=target.get('regctl_config')
    return {'REGCTL_CONFIG':str(Path(path).resolve(strict=True))} if path else {}


def service_group(target):
    # ublk drops DAC capabilities before exec: retain workspace group traversal
    # (e.g. /home/user mode 0750) without changing directory permissions.
    return Path(target['idax_root']).stat().st_gid if os.geteuid()==0 else None


def ksm_launcher(binary,output):
    """PR_SET_MEMORY_MERGE survives exec and enrolls only this owned VMM."""
    path=Path(output)/'firecracker-ksm'
    path.write_text('''#!/usr/bin/python3
import ctypes,os,sys
c=ctypes.CDLL(None,use_errno=True)
if c.prctl(67,1,0,0,0):raise OSError(ctypes.get_errno(),'PR_SET_MEMORY_MERGE')
if c.prctl(68,0,0,0,0)!=1:raise RuntimeError('KSM process enrollment readback failed')
binary='''+repr(str(binary))+'''
os.execv(binary,[binary,*sys.argv[1:]])
''')
    path.chmod(0o755);return str(path)


def ksm_process_state(pid,enabled,proc_root=Path('/proc')):
    fields={k.rstrip(':'):v for k,v in (line.split() for line in (proc_root/str(pid)/'ksm_stat').read_text().splitlines())}
    expected='yes' if enabled else 'no'
    if fields.get('ksm_merge_any')!=expected or (enabled and fields.get('ksm_mergeable')!='yes'):
        raise ValueError('VMM KSM enrollment differs from backend profile')
    return fields


def service_config(target, profile, kernel, output):
    root=Path(target['idax_root']).resolve();output=Path(output).resolve()
    if target.get('manifest_path'):
        from IDAX_sandbox.scripts.configure import render_config
        return render_config(profile['name'],Path(target['manifest_path']),output, **a_options(target),
                             fair=target.get('fair',False),memory_mib=target.get('memory_mib'))
    if profile['build_flavor']=='upstream':
        raise ValueError('upstream requires a verified build manifest')
    if target.get('service_template'):
        value=tomllib.loads(Path(target['service_template']).read_text())
    else:
        value=dict(virtualization_mode='kvm',deps_path=str(root/'build/assets'),
            tools=dict(version=(root/'config/tools-version').read_text().strip(),drive_path=str(root/'build/tools.ext4')),
            firecracker=dict(binary_path=str(root/'build/firecracker-target/x86_64-unknown-linux-musl/release/firecracker'),socket_timeout_secs=15),
            ublk=dict(daemon_binary_path=str(root/'build/cargo/release/uvm-ublk-daemon'),daemon_metrics_listen_addr='',
                      overlaybd=dict(runtime_upper_mode='hybridLogStructured',download_enable=False)),
            memory_snapshot=dict(track_dirty_pages=True,compression_enabled=False,background_download=dict(enable=False)))
    value.update(home_path=str(output/'service'),runtime_path=str(output/'sockets'))
    fc=value.setdefault('firecracker',{})
    args=re.sub(r'\s*damon_reclaim.enabled=\S+','',fc.get('boot_args','console=ttyS0 reboot=k panic=1 pci=off mitigations=off init=/init'))
    fc.update(storage_mode=profile['storage_mode'],idax_broker=str(root/'scripts/broker.py'),
              idax_native=str(root/'build/cargo/release/idax-native'),idax_cache=str(output/'native-cache'),
              idax_require_kvm_source=True,free_page_reporting=True,
              boot_args=args+' '+profile['boot_args_append'])
    if 'IDAX_SHORT_READ_MAX' in profile['env']:
        maximum=int(profile['env']['IDAX_SHORT_READ_MAX'])
        if not 4096<=maximum<=64*2**20:raise ValueError('short-read sensitivity bound must be 4 KiB..64 MiB')
        fc['boot_args']+=' native_cache.short_read=1 native_cache.short_read_max='+str(maximum)
    value['kernel']=dict(image_path=kernel['guest_kernel_path'])
    value.setdefault('ublk',{}).setdefault('overlaybd',{})['body_direct_io']=profile['body_direct_io']
    value['pool']=dict(firecracker=dict(enabled=False,startup_prewarm=False),block=dict(enabled=False,startup_prewarm=False),network=dict(maintenance_enabled=False))
    value['p2p']=dict(enabled=False);value['observability']=dict(enabled=False)
    value.setdefault('image',{}).setdefault('cache',{}).update(
        root_dir=str(output/'service/image-cache'),gc=dict(enabled=True,interval_secs=1,min_age_secs=0))
    return value


class ServiceSession:
    """Create a fresh experiment cgroup; never stop or clean up an existing service."""
    def __init__(self,target,profile,kernel,output,*,purpose='eval'):
        self.target,self.profile,self.kernel=target,profile,kernel
        self.output=Path(output).resolve();self.process=None;self.log=None;self.binding=None
        self.cgroup=None;self.created_cgroup=None;self.credentials=None;self.cleanup={}
        self.process_identity=None;self.executables={}
        self.short_path=None
        if purpose not in ('eval','prep'):raise ValueError('unknown session purpose')
        self.purpose=purpose

    def start(self):
        self.output.mkdir(parents=True,exist_ok=True)
        if shutil.disk_usage(self.output).free<=RESERVE_BYTES:raise RuntimeError('20 GiB host reserve reached')
        parent=Path(self.target.get('cgroup_parent','/sys/fs/cgroup')).resolve()
        if not parent.is_relative_to(Path('/sys/fs/cgroup')):raise ValueError('cgroup parent outside cgroupfs')
        self.cgroup=parent/('asb-'+self.purpose+'-'+uuid.uuid4().hex);self.cgroup.mkdir()
        self.created_cgroup=(self.cgroup.stat().st_dev,self.cgroup.stat().st_ino)
        for name in ('cpu.stat','memory.current','memory.max','memory.peak'):
            if not (self.cgroup/name).exists():raise RuntimeError('delegate CPU/memory cgroup controllers before running')
        self.config=service_config(self.target,self.profile,self.kernel,self.output)
        if self.target.get('manifest_path'):
            # Point AgentENV's private dependency namespace at the exact files
            # in this build. A copied versioned tools drive can conflict with a
            # later rebuild and triggers a whole-image comparison on each start.
            assets=Path(self.config['deps_path'])
            deps=self.output/'deps'
            tools=deps/'tools'/self.config['tools']['version']/'tools.ext4'
            tools.parent.mkdir(parents=True)
            tools.symlink_to(self.config['tools'].pop('drive_path'))
            for name in ('regctl','overlaybd'):
                (deps/name).symlink_to(assets/name,target_is_directory=True)
            self.config['deps_path']=str(deps)
        if self.profile['ksm']:
            self.config['firecracker']['binary_path']=ksm_launcher(self.config['firecracker']['binary_path'],self.output)
        self.short_path=Path('/tmp')/('asb-'+uuid.uuid4().hex[:12])
        self.short_path.symlink_to(self.output,target_is_directory=True)
        self.config.update(home_path=str(self.short_path/'service'),runtime_path=str(self.short_path/'sockets'))
        # Cache keys persist canonical paths; short aliases are only for sockets.
        if self.profile['storage_mode']=='idax':self.config['firecracker']['idax_cache']=str(self.output/'native-cache')
        path=self.output/'service.toml';path.write_text(toml_text(self.config))
        token=secrets.token_urlsafe(36)
        # Reserve a local port until just before launching; bind failures remain failures.
        with socket.socket() as probe:
            probe.bind(('127.0.0.1',0));port=probe.getsockname()[1]
        self.url='http://127.0.0.1:'+str(port)
        credentials_root=self.output/'credentials';(credentials_root/'aenv').mkdir(parents=True)
        self.credentials=credentials_root/'aenv/credentials'
        fd=os.open(self.credentials,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as stream:stream.write(toml_text(dict(url=self.url,api_key=token)))
        self.env=service_environment(self.profile,port,token,credentials_root,self.config['home_path'])
        self.env.update(registry_environment(self.target))
        self.log=(self.output/'server.log').open('xb')
        command=self.target.get('server',str(Path(self.target['idax_root'])/'build/cargo/release/server'))
        def enter():(self.cgroup/'cgroup.procs').write_text(str(os.getpid()))
        self.process=subprocess.Popen([command,'--config',str(path)],env=self.env,stdout=self.log,stderr=subprocess.STDOUT,
                                      preexec_fn=enter,group=service_group(self.target))
        self.process_identity=identity(self.process.pid)
        write_json(self.output/'service-identity.json',dict(pid=self.process.pid,cgroup=str(self.cgroup),
            cgroup_identity=list(self.created_cgroup),identity=self.process_identity,profile=self.profile,ready=False))
        self.binding=Binding.from_target(dict(cgroup_path=str(self.cgroup),service_pid=self.process.pid),self.output)
        deadline=time.monotonic()+60
        while True:
            if self.process.poll() is not None:raise RuntimeError('owned service exited; see server.log')
            try:
                request=urllib.request.Request(self.url+'/sandboxes',headers={'X-API-Key':token})
                with urllib.request.urlopen(request,timeout=.5) as response:
                    if response.status==200:break
            except OSError:
                if time.monotonic()>deadline:raise TimeoutError('owned service readiness')
                time.sleep(.1)
        write_json(self.output/'service-identity.json',dict(pid=self.process.pid,cgroup=str(self.cgroup),
            cgroup_identity=list(self.created_cgroup),identity=self.process_identity,profile=self.profile,ready=True))
        if self.target.get('manifest_path'):
            self.executables=observe_service(self)
        return self

    def close(self):
        import errno
        errors=[];forced_stop=False
        try:
            if self.process and self.process.poll() is None:
                if not self.process_identity or identity(self.process.pid)!=self.process_identity or (self.binding and not self.binding.owned(self.process.pid)):
                    raise RuntimeError('service ownership changed; refusing signal')
                self.process.terminate()
                try:self.process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    if identity(self.process.pid)!=self.process_identity:raise RuntimeError('service PID reused')
                    forced_stop=True;self.process.kill();self.process.wait(timeout=5)
        except Exception as exc:errors.append(repr(exc))
        finally:
            if self.log:self.log.close()
            if self.credentials:self.credentials.unlink(missing_ok=True)
        def owns_group():
            try:info=self.cgroup.stat()
            except FileNotFoundError:return False
            return (info.st_dev,info.st_ino)==self.created_cgroup
        def group_members():
            return {int(p) for f in self.cgroup.rglob('cgroup.procs') for p in f.read_text().split()}
        remaining=[];remove_seed=False
        if self.cgroup and self.cgroup.exists() and self.created_cgroup:
            if not owns_group():
                errors.append('cgroup identity changed')
            else:
                remaining=sorted(group_members())
                # A cancelled CLI can leave a child not yet returned to the engine.
                # Only members of this newly created, inode-checked cgroup qualify.
                owned={}
                for pid in remaining:
                    try:owned[pid]=identity(pid)
                    except FileNotFoundError:pass
                for sig,seconds in ((signal.SIGTERM,2),(signal.SIGKILL,2)):
                    for pid,expected in owned.items():
                        try:
                            if pid in group_members() and identity(pid)==expected:os.kill(pid,sig)
                        except ProcessLookupError:pass
                        except OSError as exc:errors.append(repr(exc))
                    deadline=time.monotonic()+seconds
                    while time.monotonic()<deadline:
                        remaining=sorted(group_members())
                        if not remaining:break
                        time.sleep(.05)
                    if not remaining:break
                if not remaining:
                    # An empty cgroup can briefly remain busy after the last exit.
                    # Directory removal errors must not leave an owned seed behind.
                    remove_seed=not errors
                    for attempt in range(6):
                        try:
                            children=(p for p in self.cgroup.rglob('*') if p.is_dir())
                            for group in sorted(children,key=lambda p:len(p.parts),reverse=True):group.rmdir()
                            self.cgroup.rmdir()
                            break
                        except OSError as exc:
                            retry=exc.errno==errno.EBUSY and attempt<5
                            if retry:time.sleep(.05)
                            if not owns_group():
                                remove_seed=False;errors.extend([repr(exc),'cgroup identity changed']);break
                            remaining=sorted(group_members())
                            if remaining or not retry:
                                errors.append(repr(exc));break
        seed=self.output/'service/secrets/sandbox-access-token-hash-seed'
        if self.process and not remaining and remove_seed:
            try:
                if seed.resolve().is_relative_to(self.output):
                    seed.unlink(missing_ok=True)
                else:errors.append('secret path outside owned service')
            except OSError as exc:errors.append(repr(exc))
        mounts=[row.split()[4] for row in Path('/proc/self/mountinfo').read_text().splitlines()
                if Path(row.split()[4]).is_relative_to(self.output)]
        credentials_removed=(not self.credentials or not self.credentials.exists()) and not seed.exists()
        if not credentials_removed:errors.append('runtime credentials remain')
        if mounts:errors.append('mounts remain under the runtime directory')
        self.cleanup=dict(processes=remaining,errors=errors,mounts=mounts,forced_stop=forced_stop,
                          credentials_removed=credentials_removed)
        if not remaining and self.short_path and self.short_path.is_symlink():
            if self.short_path.resolve()==self.output:self.short_path.unlink()
            else:errors.append('owned runtime alias changed; retained')
        write_json(self.output/'service-cleanup.json',self.cleanup)
        return self.cleanup


async def ensure_prepared_image_caches(target,profile,kernel,workloads,output):
    """Prepare once in a separate owned service/cgroup, before any measured run.

    Caller holds writer_lock through preparation, cold eviction and rollout.
    Failed preparations retain their receipts and are never reused.
    """
    started=time.monotonic_ns();key,spec=cache_key(target,profile,kernel,workloads)
    root=Path(target.get('image_cache_root',IMAGE_CACHE)).resolve()
    name=conversion_backend(profile)
    root=root/name
    pointer=root/(key+'.json')
    required=target.get('require_prepared',False)
    reason='missing cache'
    if pointer.exists():
        prepared=json.loads(pointer.read_text())
        path=Path(prepared['root']).resolve(strict=True)
        if path.parent!=root or not path.name.startswith(key[:16]+'-'):
            raise ValueError('prepared cache belongs to another backend or build')
        if prepared['spec']!=spec:raise ValueError('prepared image specification differs')
        validate_payload(prepared['files'],profile['storage_mode'])
        validate_cache(prepared['root'],prepared['files'])
        audits=prepared.get('flush_audits',[])
        # A reboot invalidates the queue evidence. Only preparation may refresh it.
        reusable=not target.get('manifest_path') or name==UPSTREAM
        if not reusable:
            boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
            reusable=len(audits)==len(spec['images']) and all(
                row.get('boot_id')==boot and row.get('backend')==profile['name']
                and row.get('build_id')==target['build_id']
                and (profile['storage_mode']!='idax' or observed_flush(row)) for row in audits)
        if reusable:
            return dict(prepared,reused=True,image_prewarm_elapsed_ns=time.monotonic_ns()-started)
        reason='missing or outdated FLUSH evidence'
    if required:
        tasks=' '.join('--task '+w['spec']['task_id'] for w in workloads)
        if len(workloads)>1:tasks+=' --combined'
        raise ValueError(f"require_prepared: {reason} for {profile['name']}. "
                         f"Run python3 -m evaluation.rollout.prepare_images {tasks} with the same target")
    root.mkdir(parents=True,exist_ok=True)
    directory=root/(key[:16]+'-'+uuid.uuid4().hex[:12])
    prep_profile=dict(profile,name=name,env=spec['conversion_env'])
    if target.get('fair'):
        target = dict(target, memory_mib=workloads[0]['spec']['memory_mib'])
    session=ServiceSession(dict(target,backend=name),prep_profile,kernel,directory,purpose='prep')
    backend=None;live=[];devices=set();failure=None;flush_audits=[]
    try:
        session.start();backend=CommandBackend(session,directory)
        for reference in spec['images']:
            memory=max(w['spec']['memory_mib'] for w in workloads if image_reference(target,w)==reference)
            response=await backend.command('start','--cold','-d','--timeout','300','--cpu','2','--memory',memory,reference)
            sid=response['stdout'].strip();uuid.UUID(sid);live.append(sid)
            if backend.shell:
                await owned_blocking(offline,session,sid)
                backend.remember_devices(sid,cold=True)
                flush_audits.append(await audit_flush(backend,sid,backend.vm_evidence[-1]))
                write_json(directory/'flush-audits.json',flush_audits)
                if target.get('manifest_path') and profile['storage_mode']=='idax' and not observed_flush(flush_audits[-1]):
                    raise RuntimeError('IDAX durable FLUSH probe failed during image preparation. Check strace and flush-audits.json')
            for path in (directory/'service').rglob('ublk.json'):
                device=json.loads(path.read_text()).get('device')
                if device:devices.add(device)
            await backend.command('delete',sid);live.remove(sid)
    except BaseException as exc:
        failure=exc;raise
    finally:
        for sid in live:
            try:await backend.command('delete',sid)
            except Exception as exc:
                if failure:failure.add_note('prep sandbox cleanup: '+repr(exc))
        try:
            cleanup=session.close();cleanup.update(ublk_cleanup(backend,devices))
            write_json(directory/'preparation-cleanup.json',cleanup)
            if any(cleanup.get(k) for k in ('processes','errors','mounts','ublk')):
                raise RuntimeError('preparation service cleanup incomplete: '+str(cleanup))
        except Exception as exc:
            if failure is None:raise
            failure.add_note('prep service cleanup: '+repr(exc))
    prepared=dict(spec=spec,root=str(directory),flush_audits=flush_audits,runtime_alias=str(session.short_path),
        files=seal_cache(directory,profile['storage_mode']),cleanup=cleanup,
        preparation_cgroup=str(session.cgroup),image_prewarm_elapsed_ns=time.monotonic_ns()-started)
    write_json(directory/'prepared.json',prepared);write_json(pointer,prepared)
    return dict(prepared,reused=False)


def owned_operation(function):
    @functools.wraps(function)
    async def call(self,*args,**kwargs):
        if self.operation_depth.get():return await function(self,*args,**kwargs)
        async with self.condition:
            await self.condition.wait_for(lambda:not self.observing)
            self.active_operations+=1
        token=self.operation_depth.set(1)
        try:return await function(self,*args,**kwargs)
        finally:
            self.operation_depth.reset(token)
            async with self.condition:
                self.active_operations-=1;self.condition.notify_all()
    return call


class CommandBackend(AgentEnvRuntime):
    def __init__(self,session,output):
        super().__init__(session)
        self.output=Path(output);self.counter=0
        self.kernel_releases=set();self.capabilities=[];self.observations=[];self.ksm_states=[]
        self.owned_devices=set();self.owned_diskseq={};self.max_live=0;self.vm_evidence=[]
        self.condition=asyncio.Condition();self.active_operations=0;self.observing=False
        self.operation_depth=contextvars.ContextVar('asb_operation_depth',default=0)
        self.host_monitor=None
        self.pfn_pool=None;self.pfn_pool_prewarm_ns=0;self.monitor_profile='calibrated'
        from sandbox_runtime_monitor import RuntimeMonitor as GuestMonitor
        guest_output=self.output/'guest';guest_output.mkdir()
        def cli(label,*args,timeout=1800):
            value=subprocess.run([self.cli,*map(str,args)],env=self.session.env,capture_output=True,text=True,timeout=timeout)
            if value.returncode:raise RuntimeError('guest monitor '+label+' failed: '+value.stderr[-1000:])
            return value.stdout
        self.guest_monitor=GuestMonitor(guest_output,cli,light=True,max_seconds=14400,
            damon_observe=getattr(self.session,'kernel',{}).get('damon_supported',False))

    @asynccontextmanager
    async def observation_window(self):
        async with self.condition:
            await self.condition.wait_for(lambda:not self.observing)
            self.observing=True
            try:await self.condition.wait_for(lambda:self.active_operations==0)
            except BaseException:
                self.observing=False;self.condition.notify_all();raise
        try:yield
        finally:
            async with self.condition:self.observing=False;self.condition.notify_all()

    @owned_operation
    async def create(self,workload):
        sid=await self.start(image_reference(self.session.target,workload),workload)
        # start() just appended this record. Keep our own reference across the
        # awaits below, as the other three cold roots may become ready first.
        lifecycle=self.lifecycle[-1]
        began=previous=time.monotonic_ns()
        phases={}
        def mark(name):
            nonlocal previous
            now=time.monotonic_ns()
            phases[name]=now-previous
            previous=now
        try:
            if self.shell:await owned_blocking(offline,self.session,sid)
            mark('offline')
            kernel=(await self.command('exec',sid,'--','uname','-r'))['stdout'].strip()
            if not kernel.startswith(self.session.kernel['expected_release_prefix']):raise ValueError('guest kernel differs from profile')
            self.kernel_releases.add(kernel)
            mark('uname')
            await self.command('exec',sid,'--','mkdir','-p','/opt/asb-input','/probe/input','/probe/work')
            mark('mkdir')
            for upload in workload.get('uploads',[]):await self.command('upload',sid,upload['source'],upload['destination'])
            census=self.session.target.get('guest_census_helper')
            if census:
                census=verify_census_helper(self.session.target,self.session.kernel)
                await self.command('upload',sid,census,'/opt/asb-input/agent_cache.py')
            mark('uploads')
            if workload.get('files'):
                directory=self.output/('inputs-'+sid);directory.mkdir()
                for name,content in workload['files'].items():
                    if Path(name).name!=name:raise ValueError('unsafe replay filename')
                    (directory/name).write_text(content)
                bundle=directory.with_suffix('.tar')
                with tarfile.open(bundle,'w') as archive:
                    for path in sorted(directory.iterdir()):archive.add(path,arcname=path.name)
                await self.command('upload',sid,bundle,'/opt/asb-input/replay.tar')
                await self.command('exec',sid,'--','bash','-c','tar -C /probe/input -xf /opt/asb-input/replay.tar && rm /opt/asb-input/replay.tar')
            mark('files')
            for index,command in enumerate(workload.get('bootstrap',[]),1):
                await self.command('exec',sid,'--','bash','-c',command)
                mark(f'bootstrap_{index}')
            probe='''# ASB_CAPABILITIES
import json
from pathlib import Path
p=Path('/sys/module/damon_reclaim/parameters/enabled');worker=p.with_name('kdamond_pid')
def read_int(name):
    path=Path(name)
    return int(path.read_text()) if path.is_file() else None
print(json.dumps(dict(has_damon_reclaim=p.is_file(),damon_enabled=p.read_text().strip() if p.is_file() else 'N',
    **{key: read_int(path) for key, path in %r.items()},
    kdamond_pid=int(worker.read_text()) if worker.is_file() else -1,
    has_asb_pagecache=Path('/proc/asb_pagecache').exists(),has_kcore=Path('/proc/kcore').exists())))
''' % {key: path for key, (path, _) in GUEST_LIMITS.items()}
            if self.session.profile.get('fair'):
                from evaluation.rollout.vm.damon import sample_guest
                capabilities=await sample_guest(self,sid,workload['spec']['memory_mib'])
                self.capabilities.append(capabilities)
                if capabilities['guest_kernel_release']!=kernel:
                    raise ValueError('guest kernel changed at capability probe')
            else:
                capabilities=json.loads((await self.command('exec',sid,'--','python3','-c',probe))['stdout'])
            if self.session.target.get('manifest_path') and self.session.profile['build_flavor']=='integrated':
                for key, (_, expected) in GUEST_LIMITS.items():
                    if capabilities.get(key) != expected:
                        raise ValueError(f'guest {key} differs from integrated bootstrap')
            if self.session.target.get('manifest_path') and capabilities.get('has_damon_reclaim') is not True:
                raise ValueError('guest lacks DAMON reclaim')
            enabled=capabilities['damon_enabled']
            if enabled!=('Y' if self.session.profile['damon'] else 'N'):raise ValueError('guest DAMON state mismatch')
            if (capabilities['kdamond_pid']>0)!=(enabled=='Y'):raise ValueError('guest DAMON worker state mismatch')
            if 'IDAX_SHORT_READ_MAX' in self.session.profile['env']:
                result=await self.command('exec',sid,'--','sh','-c',
                    'cat /sys/module/native_cache/parameters/short_read /sys/module/native_cache/parameters/short_read_max',check=False)
                expected=['Y',str(int(self.session.profile['env']['IDAX_SHORT_READ_MAX']))]
                if result['exit_code'] or result['stdout'].split()!=expected:
                    raise ValueError('Guest lacks the requested short-read knob; apply patches/idax-short-read-max.patch and rebuild/attest the Guest kernel')
                capabilities['short_read_max']=int(expected[1]);capabilities['short_read_enabled']=True
            record=capabilities
            record.update(sandbox_id=self.sandbox_ids[sid],guest_kernel_release=kernel)
            mark('capabilities')
            if self.shell:
                await self.shell.start(self.command,sid,workload)
            mark('shell')
            if not self.shell or self.monitor_profile not in ('off','light'):
                await owned_blocking(self.guest_monitor.start,sid,sid,'ready')
            mark('guest_monitor')
            if self.shell:
                version=(await self.command('exec',sid,'--','/agentenv/envd','-version'))['stdout'].strip()
                if version!=self.session.target['envd_version']:raise ValueError('unexpected guest envd version')
                record['envd_version']=version
            mark('envd')
            if not self.session.profile.get('fair'):
                self.capabilities.append(record)
            self.remember_devices(sid,cold=True)
            mark('devices')
            lifecycle.update(start_prepare_ns=previous-began,start_phases_ns=phases)
            return sid
        except BaseException:
            await self.delete(sid);raise

    @owned_operation
    async def exec(self,sid,step):
        if sid not in self.live:raise ValueError('exec outside owned sandbox')
        if self.shell or step.get('persistent'):
            return await super().exec(sid,step)
        if self.host_monitor:self.host_monitor.sample('before_tool:'+sid)
        # Guest child CPU excludes the controller and contains all command descendants.
        program='''import json,os,resource,subprocess,time
s=STEP
for name in s.get('unset_env',[]):os.environ.pop(name,None)
os.environ.update(s.get('env',{}))
a=resource.getrusage(resource.RUSAGE_CHILDREN);t=time.monotonic_ns()
argv=['bash']+(['-o','pipefail'] if s.get('pipefail',True) else [])+['-c',s['command']]
p=subprocess.run(argv,cwd=s.get('cwd'),capture_output=True,text=True)
b=resource.getrusage(resource.RUSAGE_CHILDREN)
r=dict(exit_code=p.returncode,stdout=p.stdout,stderr=p.stderr,tool_wall_ns=time.monotonic_ns()-t,guest_tool_cpu_s=b.ru_utime+b.ru_stime-a.ru_utime-a.ru_stime)
for line in p.stdout.splitlines():
 if line.startswith('ASB_RESULT='):r['validation']=json.loads(line.split('=',1)[1])
print(json.dumps(r))
'''.replace('STEP',repr(step),1)
        raw=await self.command('exec',sid,'--','python3','-c',program,timeout=step.get('timeout',1800))
        value=json.loads(raw['stdout']);self.counter+=1
        if self.host_monitor:self.host_monitor.sample('after_tool:'+sid)
        write_json(self.output/f'tool-{self.counter:06}.json',dict(sandbox_id=sid,step=step,value=value))
        return value

    @owned_operation
    async def snapshot(self,sid):
        if sid not in self.live:raise ValueError('snapshot outside owned sandbox')
        if sid not in self.guest_monitor.active:
            return await super().snapshot(sid)
        await owned_blocking(self.guest_monitor.stop,sid)
        try:value=await super().snapshot(sid)
        except BaseException as error:
            try:await owned_blocking(self.guest_monitor.start,sid,sid,'after_snapshot')
            except BaseException as restart:error.add_note('guest monitor restart failed: '+repr(restart))
            raise
        await owned_blocking(self.guest_monitor.start,sid,sid,'after_snapshot')
        return value

    @owned_operation
    async def fork(self,snapshot):
        sid=await super().fork(snapshot)
        try:
            if self.shell:await owned_blocking(offline,self.session,sid)
            if not self.shell or self.monitor_profile not in ('off','light'):
                await owned_blocking(self.guest_monitor.start,sid,sid,'fork_ready')
            self.remember_devices(sid)
        except BaseException:
            await self.delete(sid);raise
        return sid

    def remember_vm_device(self,device):
        # Only a drive observed on an owned, running VM establishes a generation.
        # Reusing the same name within a run must retain every prior observation.
        self.owned_devices.add(device)
        sequence=ublk_diskseq(device)
        self.owned_diskseq.setdefault(device,set()).add(sequence)
        return sequence

    def root_io(self, sid):
        """Read the VM's root ublk counters, excluding its memory snapshot device."""
        vm, = [r for r in self.vm_evidence if r['sandbox_id']==self.sandbox_ids[sid]]
        device=vm['device']
        seq=vm['diskseq']
        if seq is None or ublk_diskseq(device)!=seq:
            raise ValueError('root disk generation changed before I/O sample')
        stats=(Path('/sys/block')/Path(device).name/'stat').read_text().split()
        if ublk_diskseq(device)!=seq:
            raise ValueError('root disk generation changed during I/O sample')
        return dict(diskseq=seq,read_sectors=int(stats[2]),write_sectors=int(stats[6]))

    def remember_devices(self,sid,*,cold=False):
        for path in (() if self.shell else Path(self.session.config['home_path']).rglob('ublk.json')):
            value=json.loads(path.read_text())
            if value.get('device'):self.owned_devices.add(value['device'])
        if getattr(self.session,'binding',None):
            from host_prefix_compare import drives_for_vm
            vm=self.session.binding.resolve(sid)
            self.ksm_states.append(dict(sandbox_id=self.sandbox_ids.get(sid,sid),pid=vm['pid'],
                **ksm_process_state(vm['pid'],self.session.profile['ksm'],self.session.binding.proc_root)))
            if self.shell:
                connection=UnixHTTP(vm['api_socket'])
                try:
                    connection.request('GET','/vm/config');response=connection.getresponse()
                    if response.status!=200:raise RuntimeError('Firecracker runtime readback failed')
                    config=json.loads(response.read(1024*1024))
                finally:connection.close()
                row=observe_vm(self.session,vm,config,self.session.executables,cold=cold,sid=sid)
                if self.ablation:
                    machine=config['machine-config']
                    row.update(sandbox_id=self.sandbox_ids[sid],cold=cold,
                               vcpu=machine['vcpu_count'],memory_mib=machine['mem_size_mib'],
                               boot_args=(config.get('boot-source') or {}).get('boot_args'))
                row['diskseq']=self.remember_vm_device(row['device'])
                self.vm_evidence.append(row)
                return
            for drive in drives_for_vm(vm):
                if drive['block_device']:
                    path=Path(drive['path']).resolve()
                    if path.name.startswith('ublkb'):self.remember_vm_device(str(path))
        write_json(self.output/'owned-devices.json',sorted(self.owned_devices))

    @owned_operation
    async def delete(self,sid):
        if sid not in self.live:raise ValueError('delete outside owned sandbox')
        try:
            if sid in self.guest_monitor.active:await owned_blocking(self.guest_monitor.stop,sid)
            if self.host_monitor:self.host_monitor.sample('before_delete:'+sid)
        finally:
            await self.retire(sid)

    @owned_operation
    async def delete_snapshot(self,snapshot):
        if snapshot not in self.snapshots:raise ValueError('delete outside owned snapshot')
        # AgentENV exposes snapshot repository deletion through its template API.
        await self.release(snapshot)

    async def prepare_pfn_pool(self):
        if self.pfn_pool is not None:
            self.pfn_pool.wait_ready();return
        from host_backing_pfn_batch import PfnProbePool
        started=time.monotonic_ns()
        self.pfn_pool=PfnProbePool(self.output/'pfn-probes')
        await owned_blocking(self.pfn_pool.wait_ready)
        self.pfn_pool_prewarm_ns=time.monotonic_ns()-started

    async def close(self):
        if self.pfn_pool is not None:
            await owned_blocking(self.pfn_pool.close)

    async def calibrate(self,label):
        active=[sid for sid in self.live if sid in self.guest_monitor.active]
        try:
            await joined_gather(owned_blocking(self.guest_monitor.stop,sid,'calibration') for sid in active)
            return await self._calibrate(label)
        except BaseException:
            (self.output/('calibration-'+label+'-failure.txt')).write_text(traceback.format_exc())
            raise
        finally:
            await joined_gather(owned_blocking(self.guest_monitor.start,sid,sid,'after_calibration')
                                for sid in active if sid in self.live and sid not in self.guest_monitor.active)

    async def _calibrate(self,label):
        from host_backing_pfn_batch import parallel_calibration
        if self.live:await self.prepare_pfn_pool()
        vms={sid:self.session.binding.resolve(sid) for sid in self.live}
        paused=[];censuses={};mappings={}
        def vm_api(vm,method,path,body=None):
            connection=UnixHTTP(vm['api_socket'])
            try:
                connection.request(method,path,None if body is None else json.dumps(body),headers={'Content-Type':'application/json'})
                response=connection.getresponse();data=response.read()
                if response.status not in (200,204):raise RuntimeError('Firecracker calibration API failed')
                return json.loads(data) if data else None
            finally:connection.close()
        root=Path(self.session.config['home_path']);configs=[]
        for name in ('image.json','mem_image.json'):
            for path in root.rglob(name):
                value=json.loads(path.read_text())
                if isinstance(value,dict) and ('nativeIndex' in value or isinstance(value.get('lowers'),list)):configs.append(path)
        # Committed snapshots need not have a materialized mem_image.json until
        # their first restore. Their catalog still names every retained RAM layer.
        configs.extend(p for p in root.glob('**/catalog/records/*.json') if json.loads(p.read_text()).get('committed') is not None)
        configs=sorted(set(configs))
        def pause():
            for vm in vms.values():
                vm_api(vm,'PATCH','/vm',dict(state='Paused'));paused.append(vm)
        def resume():
            failures=[]
            for vm in reversed(paused):
                try:vm_api(vm,'PATCH','/vm',dict(state='Resumed'))
                except Exception as exc:failures.append(repr(exc))
            if failures:raise RuntimeError('VM resume failed: '+str(failures))
        def guest_pages():
            if not self.session.target.get('guest_census_helper'):return None
            from vmm_page_evidence import guest_file_pfn_set
            pages=set()
            for sid,vm in vms.items():
                pages.update(guest_file_pfn_set(vm['pid'],censuses[sid]['regular_file_ranges'],mappings[sid],self.live[sid]['spec']['memory_mib']))
            return pages
        # All probes, inventories and memory mappings are ready before census.
        if self.session.target.get('guest_census_helper'):
            for sid,vm in vms.items():mappings[sid]=vm_api(vm,'GET','/vm/guest-memory-regions')
            async def census(sid):
                result=await self.command('exec',sid,'--','python3','-c','import sys,json;sys.path.insert(0,"/opt/asb-input");from agent_cache import census;print(json.dumps(census()))')
                censuses[sid]=json.loads(result['stdout'])
            await joined_gather(census(sid) for sid in vms)
        census_done_ns=time.monotonic_ns()
        result=await owned_blocking(parallel_calibration,self.session.binding,configs,
            self.output/('pfn-'+label),guest_file_pfns=guest_pages,pause=pause,resume=resume,
            vmm_pids=[vm['pid'] for vm in vms.values()],
            probe_pool=self.pfn_pool,audit=self.monitor_profile=='audit',census_done_ns=census_done_ns)
        # Large raw guest ranges stay in the ignored per-observation artifact.
        write_json(self.output/('pfn-'+label)/'guest-census.json',censuses)
        result['guest_census_file']='pfn-'+label+'/guest-census.json'
        result['live_vm_count']=len(vms)
        write_json(self.output/('pfn-'+label)/'calibration.json',result)
        self.observations.append(dict(label=label,**result));return result


class RuntimeMonitor(MonitorPolicy):
    def __init__(self,profile,backend):
        super().__init__(profile);self.backend=backend

    async def milestone(self,label,*,group_id=None,branch_id=None,generation=None):
        from monitor_profiles import is_milestone
        if self.profile in ('off','light') or not is_milestone(label):return None
        if group_id is not None and branch_id is not None and generation is not None:
            key=(label,group_id,branch_id,generation)
            if key in self.seen:return None
            self.seen.add(key)
            label=f'{label}-{len(self.seen):06d}'
        if label in self.seen:return None
        self.seen.add(label);start=time.monotonic_ns()
        async with self.backend.observation_window():
            collection_started=time.monotonic_ns()
            value=await self.backend.calibrate(label)
            receipt=dict(label=label,group_id=group_id,branch_id=branch_id,generation=generation,calibration=value,monitor_pause_ns=value['monitor_pause_ns'])
            if self.profile=='audit':
                from page_chain_audit import collect
                evidence=await collect(self.backend,self.backend.output/('audit-'+label)/'pages')
                receipt['audit']=collect_audit(self.backend.session.config['home_path'],self.backend.output/('audit-'+label),page_evidence=evidence)
                receipt['monitor_pause_ns']+=evidence['monitor_pause_ns']
            receipt['observer_ns']=time.monotonic_ns()-collection_started
        receipt['observation_blocked_ns']=time.monotonic_ns()-start
        self.records.append(receipt);return receipt


def prefault_readback(path,budget):
    rows=[json.loads(line) for line in Path(path).read_text().splitlines()]
    rows=[row for row in rows if row.get('event')=='child_restore_windows']
    if not rows or any(row.get('budget_bytes')!=budget or
            type(row.get('prefault_bytes')) is not int or not 0<=row['prefault_bytes']<=budget for row in rows):
        raise ValueError('restore prefault budget readback mismatch or missing restore evidence')
    return [dict(budget_bytes=row['budget_bytes'],prefault_bytes=row['prefault_bytes']) for row in rows]


def merge_monitor(result, measurements):
    # The sampler counts terminal trajectories, the monitor counts timer ticks.
    measurements=dict(measurements)
    if 'samples' in measurements:
        measurements['host_monitor_samples']=measurements.pop('samples')
    result.update(measurements)


async def run_case(case,workload,plan,target,output, *, memory_cap_gib=None,engine_factory=None,
                   sampling_lock_fd=None):
    strict='host_cache_policy' in case
    if sampling_lock_fd is not None and (strict or 'events_sha256' in case or
                                         case['backend'] != 'agentenv-upstream' or engine_factory is None):
        raise ValueError('a coordinated writer lock is only for live upstream sampling')
    if strict:
        if (case['host_cache_policy']!=ZERO_POLICY or engine_factory is None or
                target.get('require_prepared') is not True or target.get('drop_host_caches',False) is not False or
                any(case.get(k)!=v for k,v in ablation_policy(case['backend'],lower_direct=case.get('a_direct_io'),fair=target.get('fair',False)).items())):
            raise ValueError('inconsistent zero-residency campaign settings')
    if engine_factory is None:
        profile=legacy_profile(case['backend'], case.get('ksm', target.get('ksm_policy','default')))
    else:
        options = a_options(target)
        if any(k in case and case[k] is not v for k, v in options.items()):
            raise ValueError('A settings differ from planned campaign')
        profile=get_profile(case['backend'], fair=target.get('fair',False), **options)
        if target.get('fair'):
            target=dict(target,memory_mib=workload['spec']['memory_mib'])
    profile['env'].update(case.get('env',{}))
    if engine_factory is not None:
        validate_profile(profile, target)
        target=resolve_target(case['backend'],target)
        target['persistent_shell']=True
        if case.get('build_id',target['build_id'])!=target['build_id']:
            raise ValueError('case build changed')
        case=dict(case,monitor_profile=case.get('monitor_profile','light'), **options)
    kernel=load_kernel_profile(target['kernel_profile']);output=Path(output);output.mkdir(parents=True,exist_ok=True)
    if (case.get('monitor_profile')=='audit' and profile['storage_mode']=='idax') or 'IDAX_RESTORE_PREFAULT_BYTES' in profile['env']:
        profile['env']['IDAX_FORK_TIMELINE']=str(output.resolve()/'fork-timeline.jsonl')
    if case.get('monitor_profile')=='audit' and profile['storage_mode']=='idax':
        profile['env']['IDAX_NATIVE_GC_TRACE']=str(output.resolve()/'native-runtime-gc.jsonl')
    write_json(output/'request.json',dict(case=case,workload=workload,plan=plan))
    members=[g['workload'] for g in plan['groups']] if plan['mode']=='cluster-mix' else [workload]
    identities=[dict(w['spec'],input_digest=w.get('input_digest'),trace_normalization=w.get('trace_normalization')) for w in members]
    memory_tiers={w['memory_mib'] for w in identities};branch_types={w.get('branch_type','campaign') for w in identities}
    if not target.get('manifest_path'):verify_kernel_artifact(kernel)
    runtime=output
    if engine_factory is not None:
        runtime=Path(target['runtime_root'])/case['backend']/uuid.uuid4().hex[:16]
        runtime.mkdir(parents=True,mode=0o750)
    watched=(output,) if runtime.stat().st_dev==output.stat().st_dev else (output,runtime)
    session=ServiceSession(target,profile,kernel,runtime);monitor=None;backend=None
    result=dict(status='FAIL');cap=None;preparation={};installed=None;rollout_started=False
    engine=None
    phase='preparation'
    loop=asyncio.get_running_loop();previous_term=signal.getsignal(signal.SIGTERM)
    loop.add_signal_handler(signal.SIGTERM,asyncio.current_task().cancel)
    try:
        lock = writer_lock() if sampling_lock_fd is None else writer_lock(inherited_fd=sampling_lock_fd)
        with lock,ksm_lease(profile) as saved_ksm:
            write_json(output/'host-settings-before.json',dict(ksm=saved_ksm))
            prepare=ensure_prepared_image_caches(target,profile,kernel,members,output)
            prepared=await within_disk_reserve(prepare,watched,'image preparation')
            if strict and target.get('expected_prepared')!={k:prepared[k] for k in ('root','spec','files')}:
                raise ValueError('prepared files changed since batch preflight')
            installed=install_cache(prepared,runtime)
            preparation=dict(image_prewarm_elapsed_ns=prepared['image_prewarm_elapsed_ns'],
                image_cache_reused=prepared['reused'],prepared_cache_root=prepared['root'],
                preparation_cgroup=prepared['preparation_cgroup'])
            installed['require_prepared']=target.get('require_prepared',False)
            if strict:
                installed.update(image_manifest(prepared,target))
                preparation['prepared_cache_key']=installed['cache_key']
            write_json(output/'prepared-cache.json',dict(preparation,**installed))
            if target.get('drop_host_caches',True):
                os.sync();Path('/proc/sys/vm/drop_caches').write_text('3\n')
                cold=backing_residency(installed,evict=True)
                if cold['resident_bytes']>=64*2**20:raise RuntimeError('prepared backing remains resident after cold eviction')
            settings={Path(p):v for p,v in target.get('cpu_frequency_settings',{}).items()}
            with parameter_lease(settings) as saved_frequency:
                write_json(output/'host-settings-before.json',dict(ksm=saved_ksm,cpu_frequency=saved_frequency))
                phase='service_start'
                session.start()
                phase='monitor_setup'
                if memory_cap_gib is not None:
                    from host_density import MemoryCap
                    cap=MemoryCap(session.cgroup,memory_cap_gib,disable_swap=True);cap.__enter__()
                backend=CommandBackend(session,output)
                if not strict:
                    # Historical runs observed shared prepared files only.
                    cold=backing_residency(installed)
                    preparation['pre_run_backing_resident_bytes']=cold['resident_bytes']
                    preparation['pre_run_backing_by_kind']=cold.get('by_kind')
                    write_json(output/'pre-run-backing-residency.json',cold)
                backend.monitor_profile=case.get('monitor_profile','calibrated')
                if backend.monitor_profile not in ('off','light'):await backend.prepare_pfn_pool()
                preparation['pfn_pool_prewarm_ns']=backend.pfn_pool_prewarm_ns
                if backend.monitor_profile!='off' and not strict:
                    monitor=CgroupMonitor(session.binding,output/'monitor',include_ksmd=profile['ksm'])
                backend.host_monitor=monitor
                policy=RuntimeMonitor(case.get('monitor_profile','calibrated'),backend)
                if engine_factory is not None:
                    engine=engine_factory(backend,policy)
                else:engine=RolloutEngine(backend,think_time=case.get('think_time','none'),monitor=policy,
                                     retire_on_finish=plan.get('retire_on_finish',True))
                if plan.get('convergence_seconds') is not None:
                    from run_sensitivity_and_isolation import convergence_series
                    from host_sandbox_monitor import cpu_snapshot
                    def sample():
                        cpu=cpu_snapshot(session.cgroup,include_ksmd=True)
                        ticks=sum(p['ticks'] for p in cpu['processes'].values() if p['category']=='ksmd')
                        return dict(memory_current=int((session.cgroup/'memory.current').read_text()),
                                    ksmd_cpu_usec=ticks*1e6/cpu['clock_ticks'],pages_sharing=int(Path('/sys/kernel/mm/ksm/pages_sharing').read_text()))
                    async def hold():
                        backend.convergence=await convergence_series(sample,seconds=plan['convergence_seconds'])
                    engine.before_cleanup=hold
                if strict:
                    # All service setup and image-reading checks must precede
                    # this gate. Start the sampler only after eviction, so the
                    # cost is excluded from both wall time and GiB seconds.
                    phase='zero_residency'
                    cold=check_zero_residency(installed,session,engine.run_id,output,write_json)
                    preparation.update(pre_run_backing_resident_bytes=cold['resident_bytes'],
                                       pre_run_backing_by_kind=cold['by_kind'])
                    monitor=CgroupMonitor(session.binding,output/'monitor',include_ksmd=profile['ksm'])
                    backend.host_monitor=monitor
                rollout_started=True
                phase='rollout'
                operation=(backend.run_with_renewal(engine.run,workload,plan) if engine_factory is not None
                           else engine.run(workload,plan))
                result=await within_disk_reserve(operation,watched,'rollout')
                phase='validation'
                if monitor:
                    merge_monitor(result,monitor.stop());monitor=None
                result.update(backend=case['backend'],workload=case.get('workload',','.join(w['task_id'] for w in identities)),
                    workloads=identities,memory_mib=next(iter(memory_tiers)) if len(memory_tiers)==1 else None,
                    branch_type=next(iter(branch_types)) if len(branch_types)==1 else 'mixed',
                    image=workload['spec']['image'] if len(identities)==1 else {},input_digest=workload.get('input_digest') if len(identities)==1 else None,
                    guest_kernel_release=next(iter(backend.kernel_releases)) if len(backend.kernel_releases)==1 else None,
                    guest_kernel_sha256=kernel['sha256'],
                    body_direct_io='unknown',durable_flush='unknown',monitor_profile=case.get('monitor_profile','calibrated'),
                    observations=backend.observations,guest_capabilities=backend.capabilities)
                if engine_factory is not None:
                    if strict:
                        result['rollout_start_monotonic_ns']=engine.origin
                        if engine.run_id!=result['run_id'] or engine.origin<cold['checked_ns']:
                            raise ValueError('rollout differs from zero-residency receipt')
                    result.update(build_id=target['build_id'],build_flavor=target['build_flavor'],
                                  lifecycle=backend.lifecycle,runtime=str(runtime))
                    from evaluation.rollout.events import identity as config_identity
                    effective=dict(storage_mode=profile['storage_mode'] if backend.vm_evidence else 'unknown',
                                   guest_kernel=result['guest_kernel_release'] or 'unknown',
                                   envd=target['envd_version'] if backend.vm_evidence else 'unknown',
                                   durable_flush='unknown')
                    for name in ('body_direct_io','lower_direct_io','upper_direct_io','free_page_reporting','vmm_cache','vmm_direct','broker'):
                        values={row[name] for row in backend.vm_evidence}
                        effective[name]=next(iter(values)) if len(values)==1 else 'unknown'
                    audits=prepared.get('flush_audits',[])
                    if confirmed_flush(prepared,session,effective['vmm_cache']):
                        effective['durable_flush']=True
                    if backend.vm_evidence:
                        effective['allow_internet_access']=False
                        effective['ksm']=any(row['ksm_merge_any']=='yes' for row in backend.ksm_states)
                        effective['damon']=any(row['damon_enabled']=='Y' for row in backend.capabilities)
                    result.update(body_direct_io=effective['body_direct_io'],durable_flush=effective['durable_flush'],
                                  requested=dict(profile,allow_internet_access=False),effective=effective,
                                  evidence=dict(services=session.executables,vms=backend.vm_evidence,flush_audits=audits,
                                                cli=backend.cli,cli_observed=backend.cli_observed,source='owned cgroup /proc, Firecracker API, guest'),
                                  config_id=case.get('config_id'),host_id=case.get('host_id'),
                                  run_config_id=config_identity([session.config,session.url]))
                    if strict:
                        if target.get('fair'):
                            result['evidence']['service_policy'] = dict(
                                overlaybd=session.config['ublk']['overlaybd'], p2p=session.config['p2p'],
                                snapshot=session.config.get('snapshot'), memory_snapshot=session.config['memory_snapshot'],
                                resolver=session.config['image'].get('resolver'))
                        result['evidence'].update(pool=session.config['pool'],
                                                  boot_args=session.config['firecracker']['boot_args'])
                result['vmm_ksm_states']=backend.ksm_states
                result['monitor_records']=policy.records
                result['observer_elapsed_ns']=sum(r['observer_ns'] for r in policy.records)
                result['elapsed_excluding_observer_ns']=max(0,result['elapsed_ns']-result['observer_elapsed_ns'])
                result['ksm_policy']=profile['ksm_policy'];result['backend_profile']=profile
                result['peak_live']=backend.max_live
                result['convergence']=getattr(backend,'convergence',[])
                validate_installed(installed,runtime);validate_cache(prepared['root'],prepared['files'])
                result['prepared_cache_verified']=True
                if result['status']=='PASS' and 'IDAX_RESTORE_PREFAULT_BYTES' in profile['env']:
                    result['parameter_readback']=prefault_readback(output/'fork-timeline.jsonl',int(profile['env']['IDAX_RESTORE_PREFAULT_BYTES']))
    except (Exception,asyncio.CancelledError) as exc:
        result.update(status='FAIL',error=repr(exc),failure_phase=phase)
        if phase=='rollout' and callable(getattr(engine,'failure_diagnostics',None)):
            result['failure_diagnostics']=engine.failure_diagnostics()
    finally:
        loop.remove_signal_handler(signal.SIGTERM);signal.signal(signal.SIGTERM,previous_term)
        if monitor:
            try:merge_monitor(result,monitor.stop())
            except Exception as exc:result['monitor_error']=repr(exc)
        if cap:
            try:
                result['memory_events']=cap.events_delta()
                result['memory_limits']={name:(cap.group/name).read_text().strip() for name in ('memory.max','memory.swap.max')}
            except Exception as exc:result.update(status='FAIL',memory_events_error=repr(exc))
            finally:
                try:cap.__exit__(None,None,None)
                except Exception as exc:result.update(status='FAIL',memory_restore_error=repr(exc))
        if backend:
            try:await backend.close()
            except Exception as exc:result.update(status='FAIL',probe_cleanup_error=repr(exc))
        result.update(preparation)
        if engine_factory is not None:
            if strict:
                if target.get('fair'):
                    result['fair']=True
                result.update({k:case[k] for k in ('batch','scenario','variant','sequence',
                              'guest_cache_policy','host_cache_policy')})
                result.setdefault('run_id',getattr(engine,'run_id',None) or uuid.uuid4().hex)
                if not rollout_started and not (output/'pre-run-backing-residency.json').exists():
                    write_json(output/'pre-run-backing-residency.json',
                               dict(status='FAIL',host_cache_policy=ZERO_POLICY,run_id=result['run_id'],
                                    failure_phase=phase,error=result.get('error')))
            result['require_prepared']=target.get('require_prepared',False)
            result.update({k:case[k] for k in A_DEFAULTS if k in case})
            result.update(case_id=case.get('case_id'),backend=case['backend'],build_id=target['build_id'],runtime=str(runtime),
                          storage=target['storage'],
                          host_id=case.get('host_id'),config_id=case.get('config_id'))
            if 'events_sha256' in case:
                if result.get('status')!='PASS':result.setdefault('events_sha256',case['events_sha256'])
                if result.get('events_sha256')!=case['events_sha256']:
                    result.update(status='FAIL',receipt_error='replayed events differ from the planned campaign')
        result['rollout_started']=rollout_started
        result['service_cleanup']=session.close()
        result['service_cleanup'].update(ublk_cleanup(backend))
        result['service_cleanup']['source_fds']=[] if not result['service_cleanup']['processes'] else None
        result['service_cleanup']['unreleased_sandbox_handles']=[
            getattr(backend,'sandbox_ids',{}).get(sid,sid) for sid in backend.live] if backend else []
        result['service_cleanup']['unreleased_snapshot_count']=len(getattr(backend,'snapshots',{}))
        unexpected=[]
        for pid in result['service_cleanup']['processes']:
            try:
                if Path('/proc',str(pid),'comm').read_text().strip()=='firecracker':unexpected.append(pid)
            except FileNotFoundError:pass
        result['service_cleanup']['unexpected_vms']=unexpected
        result['service_cleanup']['verified']=not any(result['service_cleanup'].get(k) for k in ('processes','ublk','unexpected_vms','errors','unreleased_sandbox_handles','unreleased_snapshot_count'))
        if not result['service_cleanup']['verified']:result['status']='FAIL'
        write_json(output/'result.json',result)
    return result
