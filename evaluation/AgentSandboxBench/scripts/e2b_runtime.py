"""Local E2B adapter. Only experiment-owned VMMs and snapshot builds are addressed."""
import asyncio
import base64
import contextvars
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import uuid

from backend_profiles import ksm_lease,parameter_lease
from evaluation_runtime import CommandBackend,RuntimeMonitor,owned_blocking,owned_operation,write_json
from experiment_disk_guard import writer_lock
from host_sandbox_monitor import CgroupDirectBinding,CgroupMonitor,identity
from kernel_capabilities import supported_release,verify_kernel_artifact
from rollout_engine import RolloutEngine

HERE=Path(__file__).resolve().parent
SHA='1982f8d5f1bc1680a36b0cdf126f605834b1633bba200d3281bccd53b86ff9ee'


def kernel_profile(config):
    w=Path(config['work_dir'])
    profile=dict(guest_kernel_path=str(w/'fc-assets/kernels/vmlinux-6.1.158/amd64/vmlinux.bin'),
                 sha256=config['sha256'],expected_release_prefix=config['expected_release_prefix'])
    if (profile['sha256'],profile['expected_release_prefix'])!=(SHA,'6.1.158'):
        raise ValueError('external kernel pin differs')
    verify_kernel_artifact(profile)
    return profile


def local_env():
    return {k:v for k,v in os.environ.items() if k.lower() not in ('http_proxy','https_proxy','all_proxy')}


def active_nbd():
    return {p.parent.name:p.read_text().strip() for p in Path('/sys/class/block').glob('nbd*/pid')}


class E2BSession:
    def __init__(self,config,out):
        self.work=Path(config['work_dir']).resolve();self.output=out;self.pid=None;self.proc=None
        self.cg=Path('/sys/fs/cgroup')/('e2b-smoke-'+uuid.uuid4().hex[:12])
        self.base_nbd=active_nbd();self.net=out/'private-run';self.created=False
        self.templates=json.loads((self.work/'templates-manifest.json').read_text())['tasks']

    def start(self):
        if shutil.disk_usage('/').free<=50*2**30:raise RuntimeError('root disk reserve')
        self.cg.mkdir();self.created=True
        (self.cg/'cgroup.subtree_control').write_text('+cpu +memory')
        if not {'cpu','memory'}<=set((self.cg/'cgroup.subtree_control').read_text().split()):raise RuntimeError('controllers unavailable')
        (self.cg/'controller').mkdir();(self.net/'netns').mkdir(parents=True)
        with (self.output/'orchestrator.log').open('w') as log:
            self.proc=subprocess.Popen(['unshare','-mnpf','--kill-child','--mount-proc','--propagation','private',
                'bash',HERE/'e2b_service.sh',self.work,self.cg,self.net],env=local_env(),stdout=log,stderr=subprocess.STDOUT)
        deadline=time.monotonic()+25
        while time.monotonic()<deadline and self.proc.poll() is None:
            for pid in (self.cg/'controller/cgroup.procs').read_text().split():
                if (Path('/proc')/pid/'exe').resolve()==self.work/'bin/orchestrator':
                    self.pid=int(pid)
                    if self.rpc('list',timeout=1,check=False).returncode==0:
                        self.binding=CgroupDirectBinding(self.cg,self.output,service_pid=self.pid);return
            time.sleep(.1)
        raise RuntimeError('orchestrator did not become ready; see orchestrator.log')

    def in_net(self,argv,timeout,**kwargs):
        return subprocess.run(['nsenter','-t',str(self.pid),'-n','--',*argv],capture_output=True,text=True,
                              timeout=timeout,env=local_env(),**kwargs)

    def rpc(self,*args,memory=2048,timeout=120,check=True):
        p=self.in_net([self.work/'bin/e2b-rpc','--addr','127.0.0.1:5008','--timeout',f'{timeout}s',
                       '--vcpu','2','--memory',str(memory),*args],timeout+5)
        if check and p.returncode:raise RuntimeError(p.stdout+p.stderr)
        return p

    def resolve(self,sid):
        found=[]
        for f in self.cg.glob('e2b/sbx-'+sid+'-*/cgroup.procs'):
            for raw in f.read_text().split():
                pid=int(raw);root=Path('/proc')/raw
                if (root/'exe').resolve()!=self.work/'fc-assets/firecrackers/v1.17-0.5.0/amd64/firecracker':continue
                args=(root/'cmdline').read_bytes().split(b'\0');sock=Path(os.fsdecode(args[args.index(b'--api-sock')+1]))
                if sock.parent==self.work/'tmp' and sock.name.startswith('fc-'+sid+'-') and self.binding.owned(pid):
                    found.append(dict(**identity(pid),socket=str(sock)))
        if len(found)!=1:raise RuntimeError(f'{sid}: {len(found)} matching VMMs')
        return found[0]

    def close(self):
        errors=[]
        if self.proc and self.proc.poll() is None:
            if self.pid and (Path('/proc')/str(self.pid)/'exe').resolve()==self.work/'bin/orchestrator':
                try:os.kill(self.pid,signal.SIGTERM)
                except ProcessLookupError:pass
            try:self.proc.wait(55)
            except subprocess.TimeoutExpired:self.proc.kill();self.proc.wait();errors.append('forced namespace shutdown')
        if self.created and self.cg.exists():
            for p in sorted([p for p in self.cg.rglob('*') if p.is_dir()],key=lambda p:-len(p.parts))+[self.cg]:
                try:p.rmdir()
                except OSError as exc:errors.append(str(exc))
        leaks={'cgroup':self.cg.exists(),'nbd':dict(active_nbd().items()-self.base_nbd.items()),
               'netns':list(map(str,(self.net/'netns').glob('*'))),'mounts':[l for l in Path('/proc/self/mountinfo').read_text().splitlines() if str(self.work)+'/' in l],
               'loops':[l for l in subprocess.check_output(['losetup','-ln','-O','BACK-FILE'],text=True).splitlines() if l.startswith(str(self.work)+'/')],
               'default_paths':[p for p in ('/fc-vm','/orchestrator') if Path(p).exists()],
               'hugepages':int(Path('/proc/sys/vm/nr_hugepages').read_text()),'errors':errors}
        return dict(leaks,verified=not any(leaks.values()))


class E2BBackend:
    observation_window=CommandBackend.observation_window
    exec=CommandBackend.exec

    def __init__(self,session,out):
        self.session=session;self.output=out;self.live={};self.snapshots={};self.pids={};self.history=[]
        self.condition=asyncio.Condition();self.observing=False;self.active_operations=0
        self.operation_depth=contextvars.ContextVar('e2b_operation_depth',default=0)
        self.counter=0;self.host_monitor=None;self.observations=[];self.retired=[]

    async def command(self,op,sid,separator,*argv,timeout=1800):
        if op!='exec' or separator!='--' or sid not in self.live:raise ValueError('invalid guest exec')
        template=self.session.templates[self.live[sid]['spec']['task_id']]
        image_env=template['image_environment']
        argv=['/usr/bin/env',*(k+'='+v for k,v in image_env.items()),*argv]
        p=await owned_blocking(self.session.in_net,[sys.executable,'-B',HERE/'e2b_envd.py',sid,str(timeout)],
                               timeout+2,input=json.dumps(argv))
        if p.returncode:raise RuntimeError(p.stderr[-4000:])
        value=json.loads(p.stdout)
        if value['exit_code']:raise RuntimeError(f'guest exit {value}')
        return value

    def bind(self,sid):
        vm=self.session.resolve(sid);self.pids[sid]=vm
        self.history.append(dict(sandbox_id=sid,**vm));write_json(self.output/'pid-bindings.json',self.history)

    async def launch(self,op,build,workload):
        spec=workload['spec'];sid='asb'+uuid.uuid4().hex[:16]
        await owned_blocking(self.session.rpc,op,sid,build,memory=spec['memory_mib'])
        self.live[sid]=workload
        try:self.bind(sid)
        except BaseException:await self.delete(sid);raise
        return sid

    @owned_operation
    async def create(self,workload):
        spec=workload['spec'];template=self.session.templates[spec['task_id']]
        if template['source_digest']!=spec['image']['digest'] or template['memory_mib']!=spec['memory_mib']:raise ValueError('template identity mismatch')
        sid=await self.launch('create',template['build_id'],workload)
        try:
            run=lambda *a:self.command('exec',sid,'--',*a)
            if not supported_release((await run('uname','-r'))['stdout'].strip(),('6.1.158',)):raise RuntimeError('unexpected E2B guest release')
            if (await run('git','-C','/testbed','rev-parse','HEAD'))['stdout'].strip()!=template['base_commit']:raise RuntimeError('guest base commit mismatch')
            await run('mkdir','-p','/opt/asb-input','/probe/input','/probe/work')
            for name in workload.get('files',{}):
                if Path(name).name!=name:raise ValueError('unsafe filename')
            files=[(Path('/probe/input')/n,s.encode()) for n,s in workload.get('files',{}).items()]
            files.extend((Path(x['destination']),Path(x['source']).read_bytes()) for x in workload.get('uploads',[]))
            for path,data in files:
                await run('python3','-c','from pathlib import Path;import sys;p=Path(sys.argv[1]);p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b"")',str(path))
                for i in range(0,len(data),49152):
                    await run('python3','-c','import base64,sys;open(sys.argv[1],"ab").write(base64.b64decode(sys.argv[2]))',str(path),base64.b64encode(data[i:i+49152]).decode())
            for cmd in workload.get('bootstrap',[]):await run('bash','-c',cmd)
            return sid
        except BaseException:await self.delete(sid);raise

    @owned_operation
    async def snapshot(self,sid):
        w=self.live[sid];bid=str(uuid.uuid4())
        self.snapshots[bid]=w
        await owned_blocking(self.session.rpc,'snapshot',sid,bid);self.bind(sid);return bid

    @owned_operation
    async def fork(self,snap):
        return await self.launch('fork',snap,self.snapshots[snap])

    @owned_operation
    async def delete(self,sid):
        if sid not in self.live:raise ValueError('unknown sandbox')
        await owned_blocking(self.session.rpc,'delete',sid);del self.live[sid];self.pids.pop(sid,None)

    @owned_operation
    async def delete_snapshot(self,snap):
        # Deferred physical deletion: descendants can retain references through other builds.
        self.snapshots.pop(snap);self.retired.append(snap)

    def release_snapshots(self):
        if self.live:raise RuntimeError('cannot unlink an active snapshot chain')
        for bid in self.retired+list(self.snapshots):
            uuid.UUID(bid)
            for path in [self.session.work/'templates'/bid,*((self.session.work/'orchestrator/template').glob(bid+'-*'))]:
                if path.exists():shutil.rmtree(path)

    async def calibrate(self,label):
        from vmm_page_evidence import process_pfn_set
        def collect():
            procs=dict(self.pids);paused=[];pages=set();stats={};start=time.monotonic_ns()
            try:
                for vm in procs.values():
                    pid=vm['pid']
                    if identity(pid)!=dict(pid=pid,start_ticks=vm['start_ticks'],boot_id=vm['boot_id']) or not self.session.binding.owned(pid):raise ValueError('stale PID')
                    os.kill(pid,signal.SIGSTOP);paused.append(pid)
                for pid in paused:
                    deadline=time.monotonic()+2
                    while any(t.read_text().rsplit(')',1)[1].split()[0] not in ('T','t') for t in Path('/proc',str(pid),'task').glob('*/stat')):
                        if time.monotonic()>deadline:raise TimeoutError('VMM stop')
                        time.sleep(.002)
                    pages.update(process_pfn_set(pid))
                for sid,pid in [('orchestrator',self.session.pid)]+[(k,v['pid']) for k,v in procs.items()]:
                    text=Path('/proc',str(pid),'smaps_rollup').read_text()
                    stats[sid]={k:int(v.split()[0]) for line in text.splitlines()[1:] for k,v in [line.split(':',1)]}
            finally:
                for pid in paused:os.kill(pid,signal.SIGCONT)
            return dict(label=label,total_host_pfn_bytes=len(pages)*os.sysconf('SC_PAGE_SIZE'),live_vm_count=len(procs),
                        file_cache_pfn_bytes=None,smaps_rollup_kib=stats,monitor_pause_ns=time.monotonic_ns()-start)
        row=await owned_blocking(collect);self.observations.append(row);write_json(self.output/'observations.json',self.observations);return row


async def run_e2b_case(case,workload,plan,target,out,profile,cap):
    if cap or case['monitor_profile'] not in ('light','calibrated'):raise ValueError('unsupported external measurement profile')
    out.mkdir(parents=True,exist_ok=True);kernel_profile(target['e2b'])
    write_json(out/'request.json',dict(case=case,plan=plan,workload=workload))
    session=E2BSession(target['e2b'],out);backend=E2BBackend(session,out);monitor=None;result=dict(status='FAIL')
    with writer_lock(),ksm_lease(profile),parameter_lease({Path(k):v for k,v in target.get('cpu_frequency_settings',{}).items()}):
        try:
            os.sync();Path('/proc/sys/vm/drop_caches').write_text('3\n')
            await owned_blocking(session.start)
            monitor=CgroupMonitor(session.binding,out/'monitor');backend.host_monitor=monitor
            policy=RuntimeMonitor(case['monitor_profile'],backend)
            engine=RolloutEngine(backend,think_time=case['think_time'],monitor=policy,retire_on_finish=plan.get('retire_on_finish',True))
            result=await engine.run(workload,plan);result.update(monitor_records=policy.records)
        except Exception as exc:result.update(status='FAIL',error=repr(exc))
        finally:
            try:
                if monitor:result.update(monitor.stop())
                if session.pid:
                    val=await owned_blocking(session.rpc,'list')
                    if 'sandboxes:' in val.stdout:raise RuntimeError('nonempty sandbox list')
            except Exception as exc:result.update(status='FAIL',cleanup_error=repr(exc))
            cleanup=await owned_blocking(session.close)
            if cleanup['verified']:
                try:backend.release_snapshots()
                except Exception as exc:cleanup.update(verified=False,snapshot_error=repr(exc))
            if not cleanup['verified']:result['status']='FAIL'
            result.update(service_cleanup=cleanup,observations=backend.observations,backend='e2b',guest_kernel_sha256=SHA)
            write_json(out/'result.json',result)
    return result
