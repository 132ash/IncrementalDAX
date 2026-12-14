"""Bounded guest publications and shared PFN queries for scheduling boundaries.

The scheduler requests each read and owns pause/resume. There is no background
whole-cache timer, synthetic workload, old fixture runner or report generator.
"""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import threading
import time

import numpy as np

from fast_cache_metadata import decode_array
from guest_cache_exporter import PAGE, REQUEST, PUBLICATION, CONTROL, STOP
from host_provider_cache import ProviderCache, account_observed_provider
from host_ram_capture import identity, parse_maps, ram_address
from host_sandbox_monitor import UnixHTTP
from kernel_cache_metadata import decode_header, PHYSICAL_MASK, PRESENT, MASK
from kernel_capabilities import supported_release
from snapshot_cache_residency import SnapshotCache, SourceTracer

ROOT = Path(__file__).resolve().parents[1]
PERIOD = 10**9
clock = time.monotonic_ns


class PublicationReader:
    """Own one guest exporter and read only validated publication buffers."""
    def __init__(self, out, container, cli, *, capture, session='parent',
                 session_name=None, lower_cache=False, expected_binding=None,
                 expected_kernel=None):
        if session not in ('parent', 'restored'):
            raise ValueError('publication must be a source or restored sandbox')
        if session_name is not None and not re.fullmatch(r'[a-zA-Z0-9_-]+', session_name):
            raise ValueError('invalid cache session name')
        self.out, self.cli, self.capture = out, cli, capture
        self.session, self.session_name = session, session_name
        self.expected_binding, self.expected_kernel = expected_binding, expected_kernel
        self.directory = out / 'live-cache' / (session_name or session)
        self.directory.mkdir(parents=True)
        self.sid = self.backend = self.lower_query = None
        self._closed = False
        self.request = 0
        code = self.directory / 'code'
        code.mkdir()
        for name in ('pfn_process_io.py', 'kernel_capabilities.py', 'host_ram_capture.py', 'host_provider_cache.py',
                     'guest_cache_exporter.py', 'kernel_cache_metadata.py',
                     'fast_cache_metadata.py', 'snapshot_cache_residency.py',
                     'snapshot_layer_metadata.py', 'snapshot_lower_owner.py'):
            shutil.copy2(ROOT / 'scripts' / name, code / name)
        (self.directory / 'source-sha256.json').write_text(json.dumps({
            p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in code.iterdir()
        }, indent=2) + '\n')

    def _start_guest_exporter(self, sid):
        if not re.fullmatch(r'[a-fA-F0-9-]{36}', sid):
            raise ValueError('invalid sandbox identity for guest exporter')
        self.sid = sid
        tools = self.directory / 'code'
        self.cli('cache-upload', 'upload', sid, tools, '/workspace/asb-export-tools')
        self.guest = '/dev/shm/asb-export-' + sid + (('-' + self.session_name) if self.session_name else '')
        self.cli('cache-start', 'exec', sid, 'bash', '-lc',
                 f'nohup timeout 930 python3 -B /workspace/asb-export-tools/guest_cache_exporter.py {sid} {self.guest} >/tmp/asb-export.log 2>&1 </dev/null &')
        self.cli('cache-ready', 'exec', sid, 'bash', '-lc',
                 f'for i in $(seq 1 100); do test -f {self.guest}/bootstrap.json && exit 0; test ! -f {self.guest}/failure.txt || break; sleep 0.1; done; cat /tmp/asb-export.log; exit 1', timeout=15)
        self.bootstrap = json.loads(self.cli('cache-bootstrap', 'exec', sid, 'cat', self.guest + '/bootstrap.json'))
        prefixes = (self.expected_kernel,) if self.expected_kernel else ('6.1.175', '6.19.9')
        if self.bootstrap['sandbox_id'] != sid or not supported_release(self.bootstrap['kernel'], prefixes):
            raise ValueError('guest exporter identity or diagnostic kernel mismatch')
        (self.directory / 'marker.json').write_text(json.dumps(self.bootstrap) + '\n')
        (self.directory / 'iomem.txt').write_text(self.bootstrap['iomem'])

    def start(self, sid, *, coordinated=True):
        if not coordinated:
            raise ValueError('publication reads must be requested by the scheduler')
        self.capture.ready()
        if self.sid is None:
            self._start_guest_exporter(sid)
        elif self.sid != sid or not hasattr(self, 'bootstrap'):
            raise ValueError('guest exporter identity or bootstrap missing')
        shutil.copy2(self.capture.directory / 'kvm-slots.tsv', self.directory / 'kvm-slots.tsv')
        self.vm, self.proof = self.capture.bind(self.directory, sid)
        self._check_rollout_binding()
        proc = identity(self.vm, Path('/proc'), Path('/sys/fs/cgroup'))
        self.pm = (proc / 'pagemap').open('rb', buffering=0)
        self.memory = (proc / 'mem').open('r+b', buffering=0)
        self.addresses = [ram_address(p, self.proof['slots']) for p in self.bootstrap['export_pfns']]
        self._start_snapshot_queries(proc)

    def _start_snapshot_queries(self, proc):
        pass  # Source RAM needs no snapshot device queries; Reader overrides this.

    def close(self):
        """Release the owned exporter, then close every local observation handle."""
        if self._closed:
            return
        self._closed = True
        errors = []
        try:
            memory = getattr(self, 'memory', None)
            if memory is not None and not memory.closed and hasattr(self, 'addresses'):
                os.pwrite(memory.fileno(), struct.pack('<Q', STOP), self.addresses[0] + REQUEST)
                raw = self.cli('cache-stopped', 'exec', self.sid, 'bash', '-lc',
                    f'for i in $(seq 1 100); do test ! -f {self.guest}/failure.txt || exit 1; '
                    f'if test -f {self.guest}/result.json; then cat {self.guest}/result.json; exit 0; fi; '
                    'sleep .05; done; exit 1', timeout=10)
                result = json.loads(raw)
                if result['status'] != 'PASS':
                    raise ValueError('guest exporter did not stop cleanly')
                (self.directory / 'guest-result.json').write_text(json.dumps(result) + '\n')
            elif getattr(self, 'sid', None) is not None and hasattr(self, 'bootstrap'):
                # Failed binding may precede opening the control page. A pidfd
                # and exact owned exporter argv avoid signalling a reused PID.
                abort = '''import os,signal,sys
pid=int(sys.argv[1]);sid,guest=sys.argv[2:]
assert pid>1
try: fd=os.pidfd_open(pid)
except ProcessLookupError: sys.exit(0)
try:
    try: args=open('/proc/'+str(pid)+'/cmdline','rb').read().rstrip(b'\\0').split(b'\\0')
    except FileNotFoundError: sys.exit(0)
    expected=[b'/workspace/asb-export-tools/guest_cache_exporter.py',sid.encode(),guest.encode()]
    assert args[-3:]==expected, 'exporter identity changed'
    try: signal.pidfd_send_signal(fd,signal.SIGTERM)
    except ProcessLookupError: pass
finally: os.close(fd)
'''
                self.cli('cache-abort', 'exec', self.sid, 'python3', '-c', abort,
                         str(int(self.bootstrap['pid'])), self.sid, self.guest, timeout=10)
        except Exception as error:
            errors.append(error)
        finally:
            for name in ('lower_query', 'backend', 'memory', 'pm'):
                handle = getattr(self, name, None)
                if handle is not None:
                    try:
                        handle.close()
                    except Exception as error:
                        errors.append(error)
        if errors:
            raise ExceptionGroup('publication cleanup failed', errors)


    def _check_rollout_binding(self):
        if self.expected_binding is not None:
            expected = self.expected_binding
            if (self.vm['pid'], str(self.vm['start_time_ticks']), self.vm['sandbox_id'], self.vm['cgroup']) != (
                    expected['pid'], str(expected['start_ticks']), expected['sandbox_id'], expected['actual_cgroup']):
                raise ValueError('cache RAM binding differs from rollout identity')
            receipt = json.loads((self.directory/'vmm-child-binding.json').read_text())
            if receipt['vmm_binding']['boot_id'] != expected['boot_id']:
                raise ValueError('cache host boot identity differs')

    def _read(self, offset, size):
        result = bytearray()
        while size:
            index, inner = divmod(offset, PAGE)
            end = index + 1
            limit = min(len(self.addresses), (offset+size+PAGE-1)//PAGE)
            while end < limit and self.addresses[end] == self.addresses[end-1]+PAGE:
                end += 1
            n = min(size, (end-index)*PAGE-inner)
            address = self.addresses[index]
            count = (inner+n+PAGE-1)//PAGE
            def entries():
                raw = os.pread(self.pm.fileno(), count*8, address//PAGE*8)
                assert len(raw) == count*8
                return np.frombuffer(raw, dtype='<u8')
            entry = entries()
            assert np.all((entry & PRESENT) != 0) and np.all((entry & MASK) != 0), 'export memory not host-resident'
            chunk = os.pread(self.memory.fileno(), n, address+inner)
            assert len(chunk) == n
            last = entries()
            assert not np.any((entry ^ last) & PHYSICAL_MASK), 'export host mapping changed'
            result.extend(chunk); offset += n; size -= n
        return bytes(result)

    def _snapshot(self):
        self.request += 1
        os.pwrite(self.memory.fileno(), struct.pack('<Q', self.request), self.addresses[0]+REQUEST)
        deadline = time.monotonic()+5
        while time.monotonic() < deadline:
            first = self._read(PUBLICATION, CONTROL.size)
            fields = CONTROL.unpack(first)
            request, sequence, size, started, ended, cached, shmem, buffers, cpu = fields
            if request == self.request and sequence and not sequence & 1:
                assert size <= self.bootstrap['capacity_bytes']
                raw = self._read(PAGE, size)
                if first == self._read(PUBLICATION, CONTROL.size):
                    decode_header(raw)
                    return raw, dict(request=request, publication=sequence//2, guest_start_ns=started,
                                     guest_end_ns=ended, guest_cached_bytes=cached, guest_shmem_bytes=shmem,
                                     guest_buffers_bytes=buffers, guest_publication_cpu_ns=cpu)
            time.sleep(.005)
        raise TimeoutError('guest cache publication timed out')

    def _bulk(self):
        values = []
        for slot in self.proof['slots']:
            raw = os.pread(self.pm.fileno(), slot['size']//PAGE*8, slot['host']//PAGE*8)
            assert len(raw) == slot['size']//PAGE*8
            data = np.frombuffer(raw, dtype='<u8'); values.append((slot, data))
        return values

    @staticmethod
    def _entries(pfns, values):
        result = np.empty(len(pfns), dtype='<u8')
        covered = np.zeros(len(pfns), dtype=bool)
        for slot, data in values:
            selected = (pfns*PAGE >= slot['guest']) & (pfns*PAGE < slot['guest']+slot['size'])
            result[selected] = data[(pfns[selected]*PAGE-slot['guest'])//PAGE]
            covered |= selected
        if not np.all(covered):
            raise ValueError('cache page outside attested RAM')
        return result

def save(path,value):
    path.write_text(json.dumps(value,indent=2)+'\n')

def mapped_device(vm):
    proc=Path('/proc')/str(vm['pid'])
    raw=(proc/'maps').read_text()
    devices={line.split()[-1] for line in raw.splitlines() if re.fullmatch(r'/dev/ublkb\d+',line.split()[-1])}
    if len(devices)!=1:raise ValueError(f'non-unique mapped snapshot device: {devices}')
    path=devices.pop()
    st=(proc/'root'/path.lstrip('/')).stat()
    matches=[r for line,r in zip(raw.splitlines(),parse_maps(raw)) if line.split()[-1]==path]
    if not all((r['device'],r['inode'],r['permissions'])==(st.st_dev,st.st_ino,'rw-p') for r in matches):
        raise ValueError('actual VMM mapping differs from the device')
    return path,(st.st_dev,st.st_ino,st.st_rdev),matches

class Reader(PublicationReader):
    def _start_snapshot_queries(self,proc):
        self.backend=SnapshotCache(proc,self.proof['slots'],self.directory,dispatch_counts=True)
        receipt=self.binding_row
        paths={r['path'] for r in self.backend.regions if r['path'].startswith('/dev/ublkb')}
        if self.backend.identity!=tuple(receipt['device_identity']) or paths!={receipt['device_path']}:
            raise ValueError('RAM-slot device differs from saved sandbox binding')
        d=self.directory/'lower-query';d.mkdir()
        self.lower_query=SnapshotCache(proc,[],d,file_path=self.lower_layer.path,dispatch_counts=True)
        if self.lower_query.identity[:2]!=(receipt['lower_device'],receipt['lower_inode']):
            raise ValueError('lower file identity changed')

class DeviceRound:
    """Both shared observations stay inside every contributing guest publication pair."""
    def __init__(self,provider,roles,deadline=None):
        self.deadline=deadline
        self.provider=provider;self.active=set(roles);self.cv=threading.Condition()
        self.arrived=[set(),set()];self.frames=[None,None];self.failed=None;self.matches={}
    def drop(self,role):
        with self.cv:self.active.discard(role);self.cv.notify_all()
    def frame(self,role,i):
        with self.cv:
            self.arrived[i].add(role);self.cv.notify_all()
            timeout=45 if self.deadline is None else min(45,max(0,(self.deadline-time.monotonic_ns())/PERIOD))
            if not self.cv.wait_for(lambda:self.failed or self.active<=self.arrived[i],timeout):
                self.failed='shared provider barrier timeout';self.cv.notify_all()
            if self.failed:raise RuntimeError(self.failed)
            if self.frames[i] is None:
                try:self.frames[i]=self.provider.snapshot()
                except Exception as e:
                    self.failed=repr(e);self.cv.notify_all();raise
            return self.frames[i]
    def match(self,role,b,a,h,d,l,left,right):
        current=set()
        _,four=account_observed_provider(b,a,h,d,l,*self.frames,decoded=(left,right),current_pfns=current)
        self.matches[role]=(current,four)
        return len(four)

def dispatch(q):
    words=[]
    for key in ('nent','nexit'):
        v=ctypes.c_uint64();tid=ctypes.c_uint64(threading.get_native_id())
        rc=q.lib.bpf_map_lookup_elem(q.service.fds[key],ctypes.byref(tid),ctypes.byref(v))
        if rc and ctypes.get_errno()!=errno.ENOENT:raise RuntimeError('dispatch evidence unreadable')
        words.append(v.value)
    return words

def prime_tracers(out,resources):
    # Both attachment and map discovery are independent of guest RAM. Leave all banks free.
    for source in ('backend','lower'):
        directory=out/('pre-attached-'+source);directory.mkdir()
        key=os.getpid(),source
        lib=ctypes.CDLL('libbpf.so.1',use_errno=True)
        with SourceTracer.lock:
            if key in SourceTracer.sources:raise RuntimeError('source tracer already active')
            service=SourceTracer(key,directory,lib,dispatch_counts=True)
            SourceTracer.sources[key]=service
        def release_empty(s=service):
            with SourceTracer.lock:
                if SourceTracer.sources.get(s.key) is s and not s.leased:
                    del SourceTracer.sources[s.key];s.stop()
        resources.callback(release_empty)

def api(vm, method, state=None):
    conn = UnixHTTP(vm['api_socket'])
    conn.timeout = 5
    try:
        conn.request(method, '/vm' if state else '/', json.dumps({'state': state}) if state else None,
                     {'Content-Type': 'application/json'})
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != (204 if state else 200):
            raise RuntimeError(f'{method} {state}: HTTP {resp.status}')
        return json.loads(raw)['state'] if raw else None
    finally:
        conn.close()

def sweep(c, role, before, group, row):
    def read(name, fn, *args):
        start = clock()
        try:
            return fn(*args)
        finally:
            row['stages'][name] = [start, clock()]
    left = decode_array(before)
    pfns = left[1][left[1][:,1] != 0, 0]
    a = read('vmm_first', c._bulk)
    c.backend.regions = read('maps_before', c.backend.ram_regions)
    off = read('direct_offsets', c.backend.offsets, pfns)
    d1 = read('direct_first', c.backend.query, off)
    lo = read('lower_offsets', c.lower_layer.offsets, off)
    l1 = read('lower_first', c.lower_query.query, lo)
    read('provider_first', group.frame, role, 0)
    b = read('vmm_middle', c._bulk)
    read('provider_last', group.frame, role, 1)
    d2 = read('direct_last', c.backend.query, off)
    l2 = read('lower_last', c.lower_query.query, lo)
    z = read('vmm_last', c._bulk)
    c.backend.regions = read('maps_after', c.backend.ram_regions)
    changed = c.backend.offsets(pfns) != off
    d2[changed] = 0
    l2[changed] = 0
    row.update(host_start=row['stages']['vmm_first'][0], host_end=row['stages']['maps_after'][1],
               direct_queries=c.backend.query_statistics, lower_queries=c.lower_query.query_statistics)
    host = np.column_stack((pfns, *(c._entries(pfns,x) for x in (a,b,z))))
    return left, host, np.column_stack((pfns,off,d1,d2)), np.column_stack((pfns,lo,l1,l2))
