"""Read only an owned service's VMMs; bind sandbox identity through Firecracker MMDS."""
import http.client
import json
import math
import os
from pathlib import Path
import resource
import socket
import subprocess
import threading
import time

FIELDS=['timestamp_ns','monotonic_ns','elapsed_ns','sandbox_id','role','session_id','phase',
        'pid','start_ticks','user_ticks','system_ticks','rss_kib','read_bytes','write_bytes','rchar','wchar',
        'pss_kib','pss_anon_kib','pss_file_kib','pss_shmem_kib','scan_duration_ns','pss_scan_duration_ns']


def identity(pid,proc_root=Path('/proc')):
    values=(proc_root/str(pid)/'stat').read_text().rsplit(')',1)[1].split()
    return dict(pid=pid,start_ticks=values[19],boot_id=(proc_root/'sys/kernel/random/boot_id').read_text().strip())


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self,path):super().__init__('localhost',timeout=.5);self.path=str(path)
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);self.sock.settimeout(self.timeout);self.sock.connect(self.path)


def sandbox_id(socket_path):
    connection=UnixHTTP(socket_path)
    try:
        connection.request('GET','/mmds');response=connection.getresponse()
        if response.status!=200:raise RuntimeError('MMDS HTTP status '+str(response.status))
        body=response.read(1024*1024)
        # MMDS also contains access-token hashes; never persist/log its complete body.
        return json.loads(body).get('instanceID')
    finally:connection.close()


class Binding:
    @staticmethod
    def from_target(target, raw, **kwargs):
        if isinstance(target, str):
            return Binding(target, raw, **kwargs)
        if target.get('cgroup_path'):
            return CgroupDirectBinding(target['cgroup_path'], raw,
                                       service_pid=target.get('service_pid'), **kwargs)
        return Binding(target['container'], raw, **kwargs)

    def __init__(self,container,raw,proc_root=Path('/proc'),cgroup_root=Path('/sys/fs/cgroup')):
        info=json.loads(subprocess.check_output(['docker','inspect',container],text=True,timeout=10))[0]
        assert info['State']['Running'] and info['Config']['Labels']['agentsandboxbench.run_id']==raw.parents[2].name
        assert info['Config']['Labels']['agentenv.experiment']=='isolated-storage-check'
        self.proc_root=proc_root
        self.cgroup_text=(proc_root/str(info['State']['Pid'])/'cgroup').read_text()
        lines=[s[3:] for s in self.cgroup_text.splitlines() if s.startswith('0::')];assert len(lines)==1 and lines[0]!='/'
        self.private_service_cgroup=cgroup_root/lines[0].lstrip('/')
        if info['Config']['Labels'].get('asb.vmm-child-cgroup')=='on':
            parent=Path(info['Config']['Labels']['asb.vmm-parent'])
            assert parent.is_relative_to(cgroup_root) and parent.name.startswith('asbvmm')
            relative='/'+str(parent.relative_to(cgroup_root))
            assert str(Path(lines[0]).parent)==relative, 'service is outside explicit experiment parent'
            lines=[relative]
        self.cgroup_path=lines[0];self.cgroup=cgroup_root/lines[0].lstrip('/')
        assert self.cgroup.is_dir()

    def owned(self,pid):
        lines=(self.proc_root/str(pid)/'cgroup').read_text().splitlines()
        return any(s=='0::'+self.cgroup_path or s.startswith('0::'+self.cgroup_path+'/') for s in lines)

    def resolve(self,sid):
        matches=[];pids=set()
        for f in self.cgroup.rglob('cgroup.procs'):pids.update(map(int,f.read_text().split()))
        for pid in sorted(pids):
            root=self.proc_root/str(pid)
            try:
                if (root/'comm').read_text().strip()!='firecracker' or not self.owned(pid):continue
                before=identity(pid,self.proc_root);args=(root/'cmdline').read_bytes().split(b'\0')
                if b'--api-sock' not in args:continue
                path=Path(args[args.index(b'--api-sock')+1].decode());assert path.is_absolute()
                host_path=root/'root'/str(path).lstrip('/')
                if sandbox_id(host_path)==sid:
                    assert identity(pid,self.proc_root)==before and self.owned(pid)
                    matches.append(dict(**before,api_socket=str(host_path),cgroup=self.cgroup_path,
                        binding_source='owned service cgroup + Firecracker GET /mmds instanceID'))
            except (FileNotFoundError,ProcessLookupError,ConnectionError,OSError):continue
        assert len(matches)==1,'sandbox/VMM binding is missing or ambiguous: '+sid
        return matches[0]


class CgroupDirectBinding(Binding):
    def __init__(self, cgroup_path, raw, service_pid=None,
                 proc_root=Path('/proc'), cgroup_root=Path('/sys/fs/cgroup')):
        root = Path(cgroup_root).resolve()
        requested = Path(cgroup_path)
        if '..' in requested.parts:
            raise ValueError('cgroup traversal is forbidden')
        path = (requested if requested.is_relative_to(root) else
                root/str(requested).lstrip('/')).resolve()
        if path == root or not path.is_relative_to(root) or not path.is_dir():
            raise ValueError('an existing non-root experiment cgroup is required')
        self.proc_root = Path(proc_root)
        self.cgroup = self.private_service_cgroup = path
        self.cgroup_path = '/' + str(path.relative_to(root))
        self.cgroup_text = '0::' + self.cgroup_path + '\n'
        if service_pid is not None and not self.owned(service_pid):
            raise ValueError('service PID is outside the experiment cgroup')


def cpu_snapshot(cgroup, proc_root=Path('/proc'), *, include_ksmd=False):
    cgroup, proc_root = Path(cgroup), Path(proc_root)
    stats = dict((k,int(v)) for k,v in (r.split() for r in (cgroup/'cpu.stat').read_text().splitlines()))
    processes = {}
    pids = {int(p) for file in cgroup.rglob('cgroup.procs') for p in file.read_text().split()}
    candidates = set(pids)
    if include_ksmd:
        candidates.update(int(p.name) for p in proc_root.iterdir() if p.name.isdigit())
    errors = []
    for pid in sorted(candidates):
        root = proc_root/str(pid)
        try:
            comm = (root/'comm').read_text().strip()
            if pid not in pids and comm != 'ksmd':continue
            values = (root/'stat').read_text().rsplit(')',1)[1].split()
            category = ('ksmd' if comm=='ksmd' else 'vmm' if comm=='firecracker' else
                        'broker' if comm in ('server','broker.py') else
                        'storage' if comm in ('idax-native','uvm-ublk-daemon') else 'other')
            processes[str(pid)+':'+values[19]] = dict(category=category,
                ticks=int(values[11])+int(values[12]), in_cgroup=pid in pids)
        except (FileNotFoundError, ProcessLookupError):continue
        except PermissionError as exc:errors.append(str(exc))
    return dict(monotonic_ns=time.monotonic_ns(), cgroup=stats, processes=processes,
                clock_ticks=os.sysconf('SC_CLK_TCK'), ksmd_requested=include_ksmd,
                ksmd_observed=any(p['category']=='ksmd' for p in processes.values()), errors=errors)


def cpu_delta(before, after):
    if before['clock_ticks'] != after['clock_ticks']:raise ValueError('CPU tick rate changed')
    counters = {k:after['cgroup'][k]-before['cgroup'][k] for k in ('usage_usec','user_usec','system_usec')}
    if any(v<0 for v in counters.values()):raise ValueError('cgroup CPU counter reset')
    parts = dict(vmm=0.0, broker=0.0, storage=0.0, ksmd=0.0, other=0.0)
    for key, row in after['processes'].items():
        old = before['processes'].get(key)
        # New PIDs are charged from zero only when born after the first sample.
        if old is None:
            start = int(key.split(':')[1])*10**9/after['clock_ticks']
            if start < before['monotonic_ns']:continue
        ticks = row['ticks']-(old['ticks'] if old else 0)
        if ticks<0:raise ValueError('process CPU counter reset')
        parts[row['category']] += ticks*1e6/after['clock_ticks']
    outside_ksmd = parts['ksmd'] if not any(p['category']=='ksmd' and p['in_cgroup'] for p in after['processes'].values()) else 0
    complete = not (before['errors'] or after['errors']) and (not after['ksmd_requested'] or (before['ksmd_observed'] and after['ksmd_observed']))
    return dict(usage_usec=counters['usage_usec']+outside_ksmd, cgroup_usage_usec=counters['usage_usec'],
                user_usec=counters['user_usec'], system_usec=counters['system_usec'],
                components_usec=parts, complete=complete,
                component_scope='sampled live processes; cgroup total also retains exited-process CPU',
                ksmd_scope='global host thread, separately added to owned cgroup CPU')


def _pressure_us(group):
    """Read cumulative stall microseconds from this cgroup only, when supported."""
    pressure = {}
    for resource in ('io', 'cpu'):
        try:
            lines = (group / (resource + '.pressure')).read_bytes().splitlines()
        except OSError:
            # PSI may be unavailable or disabled independently of cpu.stat.
            continue
        counters = {}
        for line in lines:
            fields = line.split()
            if not fields or fields[0] not in (b'some', b'full'):
                continue
            totals = [v[6:] for v in fields[1:] if v.startswith(b'total=')]
            if len(totals) != 1 or not totals[0].isdigit() or len(totals[0]) > 20:
                continue
            value = int(totals[0])
            if value < 2**64:
                counters[fields[0].decode('ascii')] = value
        if counters:
            pressure[resource] = counters
    return pressure


class CgroupMonitor:
    """Shared 100 ms sampler used by the unified runner; boundaries are explicit."""
    batch_size = 8192

    def __init__(self, binding, output, *, include_ksmd=False, interval=.1):
        self.binding, self.output = binding, Path(output)
        self.include_ksmd, self.interval = include_ksmd, interval
        self.samples = []; self.error = None; self.lock = threading.Lock()
        self._series = self.output / 'host-timeseries.jsonl'
        self._stream = None
        self.stop_event = threading.Event()
        self.output.mkdir(parents=True, exist_ok=True)
        self.sample('start')
        self.thread = threading.Thread(target=self.collect, daemon=True)
        self.thread.start()

    def sample(self, boundary=None):
        with self.lock:
            group = self.binding.cgroup
            row = dict(cpu=cpu_snapshot(group,self.binding.proc_root,include_ksmd=self.include_ksmd),
                       memory_current=int((group/'memory.current').read_text()),
                       memory_peak=int((group/'memory.peak').read_text()),
                       memory_stat=dict((k,int(v)) for k,v in (s.split() for s in (group/'memory.stat').read_text().splitlines())),
                       boundary=boundary, monotonic_ns=time.monotonic_ns())
            pressure = _pressure_us(group)
            if pressure:
                row['pressure_us'] = pressure
            io_file = group / 'io.stat'
            if io_file.exists() and boundary in ('start','end'):
                counters = {}
                for line in io_file.read_text().splitlines():
                    for item in line.split()[1:]:
                        key, value = item.split('=')
                        counters[key] = counters.get(key,0) + int(value)
                row['io_stat'] = counters
            self.samples.append(row)
            # Short runs still defer all writes until measurement ends.
            if len(self.samples) >= self.batch_size:
                self._flush()
                self.samples.clear()
            return row

    def _flush(self):
        if self._stream is None:
            self._stream = self._series.open('x')
        self._stream.writelines(json.dumps(s)+'\n' for s in self.samples)
        self._stream.flush()

    def collect(self):
        try:
            while not self.stop_event.wait(self.interval):self.sample()
        except Exception as exc:self.error = exc

    def stop(self):
        self.stop_event.set(); self.thread.join(timeout=10)
        if self.thread.is_alive():raise TimeoutError('cgroup sampler did not stop')
        try:
            if self.error:raise self.error
            self.sample('end')
            spilled = self._stream is not None
            self._flush()
        finally:
            if self._stream is not None:
                self._stream.close()
        if spilled:
            with self._series.open() as stream:
                return self._summarize(map(json.loads, stream))
        return self._summarize(iter(self.samples))

    def _summarize(self, rows):
        # Integrate over consecutive observations, including across batch boundaries.
        start = end = next(rows)
        count, complete = 1, True
        peak, anon = start['memory_peak'], start['memory_stat'].get('anon',0)
        parts = {}

        def intervals():
            nonlocal count, peak, anon, complete, end
            for row in rows:
                count += 1
                peak = max(peak, row['memory_peak'])
                anon = max(anon, row['memory_stat'].get('anon',0))
                delta = cpu_delta(end['cpu'], row['cpu'])
                for key, value in delta['components_usec'].items():
                    parts[key] = parts.get(key, 0.0) + value
                complete = complete and delta['complete']
                yield (end['memory_current']+row['memory_current'])/2 * (
                    row['monotonic_ns']-end['monotonic_ns'])/1e9/2**30
                end = row

        integral = sum(intervals())
        total=cpu_delta(start['cpu'],end['cpu'])
        total['components_usec']=parts
        total['unattributed_cgroup_usec']=max(0,total['cgroup_usage_usec']-sum(v for k,v in total['components_usec'].items() if k!='ksmd'))
        total['complete']=total['complete'] and complete
        result = dict(host_total_cpu=total,
                      memory_peak_bytes=peak, anon_peak_bytes=anon,
                      memory_gib_seconds=integral, samples=count, interval_seconds=self.interval)
        if 'io_stat' in start and 'io_stat' in end:
            result['io_delta']={k:v-start['io_stat'].get(k,0) for k,v in end['io_stat'].items()}
        if 'pgmajfault' in start['memory_stat'] and 'pgmajfault' in end['memory_stat']:
            result['major_faults']=end['memory_stat']['pgmajfault']-start['memory_stat']['pgmajfault']
        (self.output/'host-summary.json').write_text(json.dumps(result,indent=2)+'\n')
        return result


def read(pid,proc_root=Path('/proc'),pss=False,*,pss_timestamps=False):
    root=proc_root/str(pid);values=(root/'stat').read_text().rsplit(')',1)[1].split()
    status=dict(s.split(':',1) for s in (root/'status').read_text().splitlines() if ':' in s)
    io=dict(s.split(':',1) for s in (root/'io').read_text().splitlines())
    result=dict(start_ticks=values[19],user_ticks=int(values[11]),system_ticks=int(values[12]),rss_kib=int(status['VmRSS'].split()[0]),
                **{k:int(io[k]) for k in ('read_bytes','write_bytes','rchar','wchar')})
    begin=time.monotonic_ns()
    if pss:
        memory=dict(s.split(':',1) for s in (root/'smaps_rollup').read_text().splitlines() if ':' in s)
        assert 'Pss' in memory,'PSS is unavailable'
        result.update({target:int(memory[source].split()[0]) if source in memory else '' for source,target in
            [('Pss','pss_kib'),('Pss_Anon','pss_anon_kib'),('Pss_File','pss_file_kib'),('Pss_Shmem','pss_shmem_kib')]})
        end=time.monotonic_ns()
        result['pss_scan_duration_ns']=end-begin
        if pss_timestamps:result.update(pss_read_start_monotonic_ns=begin,pss_read_end_monotonic_ns=end)
    return result


def validate_pss_interval(value):
    value=float(value)
    if not math.isfinite(value) or value<1e-9 or not math.isfinite(value*10**9):
        raise ValueError('PSS interval must be finite and at least 1 nanosecond')
    return value


class HostMonitor:
    def __init__(self,binding,sid,role,token,directory,phase,*,pss_interval_seconds=1,max_seconds=1800):
        self.pss_interval_seconds=validate_pss_interval(pss_interval_seconds)
        if not 0 < max_seconds <= 17400:raise ValueError("invalid collector lifetime")
        self.max_seconds=max_seconds
        self.binding=binding;self.sid=sid;self.role=role;self.token=token;self.directory=directory;self.phase=phase
        self.vmm=binding.resolve(sid);self.stop_event=threading.Event();self.ready=threading.Event();self.receipt=None
        directory.mkdir(parents=True,exist_ok=False)
        self.thread=threading.Thread(target=self.collect,name='vmm-'+sid[-8:],daemon=True);self.thread.start()
        if not self.ready.wait(5):
            self.stop_event.set();self.thread.join(timeout=10)
            raise TimeoutError('host VMM monitor readiness timeout')
        if self.receipt is not None and self.receipt['status']=='FAIL':raise RuntimeError('host VMM monitor failed at readiness')

    def collect(self):
        started=time.monotonic_ns();next_pss=started;count=0;pss_count=0;error=None;max_read=0;previous=None;max_gap=0
        try:
            with (self.directory/'host-vmm.tsv').open('x',buffering=1) as f:
                f.write('\t'.join(FIELDS)+'\n')
                while True:
                    now=time.monotonic_ns();pid=self.vmm['pid']
                    if previous is not None:max_gap=max(max_gap,now-previous)
                    previous=now
                    assert identity(pid)=={k:self.vmm[k] for k in ('pid','start_ticks','boot_id')} and self.binding.owned(pid),'VMM identity/cgroup changed'
                    value=read(pid,pss=now>=next_pss)
                    assert value['start_ticks']==self.vmm['start_ticks']
                    if now>=next_pss:pss_count+=1;next_pss=now+int(self.pss_interval_seconds*10**9)
                    value.update(timestamp_ns=time.time_ns(),monotonic_ns=now,elapsed_ns=now-started,
                        sandbox_id=self.sid,role=self.role,session_id=self.token,phase=self.phase,pid=pid,
                        scan_duration_ns=time.monotonic_ns()-now)
                    max_read=max(max_read,value['scan_duration_ns']);f.write('\t'.join(str(value.get(k,'')) for k in FIELDS)+'\n');count+=1
                    self.ready.set()
                    if self.stop_event.is_set():break
                    if time.monotonic_ns()-started>self.max_seconds*10**9:raise TimeoutError('host monitor lifetime exceeded')
                    self.stop_event.wait(max(0,.1-(time.monotonic_ns()-now)/1e9))
        except Exception as exc:error=repr(exc)
        usage=resource.getrusage(resource.RUSAGE_THREAD)
        self.receipt=dict(status='FAIL' if error else 'PASS',error=error,sandbox_id=self.sid,role=self.role,session_id=self.token,
            identity=self.vmm,samples=count,pss_samples=pss_count,interval_seconds=.1,pss_interval_seconds=self.pss_interval_seconds,
            clock_ticks=os.sysconf('SC_CLK_TCK'),cpu_user_seconds=usage.ru_utime,cpu_system_seconds=usage.ru_stime,
            max_scan_duration_ns=max_read,max_sample_interval_ns=max_gap,elapsed_ns=time.monotonic_ns()-started,
            scope='owned VMM process only; excludes shared service/block-provider processes; PSS is proportional residency, not unique physical file cache')
        (self.directory/'collector-status.json').write_text(json.dumps(self.receipt,indent=2)+'\n');self.ready.set()

    def stop(self):
        self.stop_event.set();self.thread.join(timeout=10)
        assert not self.thread.is_alive(),'host monitor did not stop'
        assert self.receipt and self.receipt['status']=='PASS',self.receipt
        return self.receipt
