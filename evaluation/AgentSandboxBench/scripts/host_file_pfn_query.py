"""Opt-in, one pinned regular disk file and one bounded range; no payload reads.

Import/replay helpers do not attach probes. The CLI requires --live-query.
SnapshotCache and its mincore-resident-only contract are unchanged.
"""
import argparse
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import threading
import time
import traceback

import numpy as np
from host_file_monitor import mincore_permission
from host_schedule_files import filesystem_magic, permission_evidence
from kernel_cache_metadata import MASK
from snapshot_cache_residency import BatchEntries, _query_clock, _query_cost
from vmm_page_evidence import kernel_identity

PAGE=4096
MAX_CHUNK_PAGES=65536
RAW_BUDGET=2**30
VERSION='host-file-pfn-query-v1'
FOLIO=1<<63
EXCEPTION=1<<62
INVALID=1<<61
FIELDS=('device','inode','rdev','mode','size','mtime_ns','ctime_ns')


def probe_environment(environ=None,module_root=None):
    """Resolve split source/build headers from the running kernel's Kbuild link."""
    env=dict(os.environ if environ is None else environ,BPFTRACE_MAX_MAP_KEYS=str(MAX_CHUNK_PAGES))
    root=Path(module_root) if module_root is not None else Path('/lib/modules')/os.uname().release
    build=(root/'build').resolve();source=(build/'source').resolve()
    if 'BPFTRACE_KERNEL_SOURCE' not in env and (source/'include/linux/kconfig.h').is_file():
        env.update(BPFTRACE_KERNEL_SOURCE=str(source),BPFTRACE_KERNEL_BUILD=str(build))
    return env


def file_identity(info):
    return dict(zip(FIELDS,(info.st_dev,info.st_ino,info.st_rdev,info.st_mode,
        info.st_size,info.st_mtime_ns,info.st_ctime_ns)))


def chunks(first,pages,size):
    if (any(type(n) is not int for n in (first,pages,size)) or first<0 or pages<=0 or
            (first+pages)*PAGE>2**63-1 or first+pages>(size+PAGE-1)//PAGE):
        raise ValueError('explicit range must be positive and within the pinned file')
    if pages*32>=RAW_BUDGET:raise ValueError('range exceeds 1 GiB raw-record budget')
    for start in range(first,first+pages,MAX_CHUNK_PAGES):
        count=min(MAX_CHUNK_PAGES,first+pages-start)
        yield start,count,min(count*PAGE,size-start*PAGE)


def decode_rows(rows):
    """Rows: absolute file-page offset, mincore bit, return found, encoded result."""
    if rows.ndim!=2 or rows.shape[1]!=4 or len(rows)>MAX_CHUNK_PAGES:
        raise ValueError('invalid bounded host-file rows')
    bits,found,codes=rows[:,1],rows[:,2],rows[:,3]
    if np.any((bits!=0)&(bits!=1)) or np.any((found!=0)&(found!=1)):
        raise ValueError('invalid mincore/found bit')
    missing=found==0
    if np.any(missing & (codes!=0)):raise ValueError('missing return cannot carry a value')
    tags=codes & np.uint64((1<<64)-1-MASK)
    null=(~missing)&(codes==0);folio=(~missing)&(tags==FOLIO)
    exception=(~missing)&(tags==EXCEPTION);invalid=(~missing)&(codes==INVALID)
    states={'MISSING_KERNEL_RETURN':missing,'NO_FOLIO_OBSERVED':null&(bits==0),
        'NULL_MINCORE_CONFLICT':null&(bits==1),'FOLIO_PRESENT_MINCORE_SET':folio&(bits==1),
        'FOLIO_PRESENT_MINCORE_CLEAR':folio&(bits==0),'XARRAY_EXCEPTION':exception,
        'INVALID_FOLIO':invalid,'INVALID_ENCODING':~(missing|null|folio|exception|invalid)}
    counts={name:int(mask.sum()) for name,mask in states.items() if np.any(mask)}
    pfns=row_pfns(rows)
    known={'FOLIO_PRESENT_MINCORE_SET','FOLIO_PRESENT_MINCORE_CLEAR','NO_FOLIO_OBSERVED'}
    unknown=sum(v for k,v in counts.items() if k not in known)
    return dict(status='PARTIAL' if unknown else 'OBSERVED_NONATOMIC',pages=len(rows),
        state_counts=dict(counts),unknown_pages=unknown,mincore_set_pages=int(rows[:,1].sum()),
        confirmed_pfn_union_bytes=len(pfns)*PAGE,
        complete_listed_pfn_union_bytes=None if unknown else len(pfns)*PAGE,
        snapshot_atomic=False,scope='PFNs observed during this chunk, not a simultaneous whole-file or sandbox total')


def row_pfns(rows):
    codes=rows[:,3]
    folio=(rows[:,2]==1)&((codes & np.uint64((1<<64)-1-MASK))==FOLIO)
    return set(map(int,np.unique(codes[folio]&MASK).tolist()))


def resident_spans(vector, *, gap_pages=256):
    """Merge only nearby resident offsets; no content is read or faulted."""
    offsets=np.flatnonzero(np.asarray(vector,dtype=np.uint8)&1)
    if not len(offsets):return []
    splits=np.flatnonzero(np.diff(offsets)>gap_pages)+1
    starts=offsets[np.r_[0,splits]];ends=offsets[np.r_[splits-1,len(offsets)-1]]+1
    return [(int(a),int(b-a)) for a,b in zip(starts,ends)]


def resident_vector(fd, size):
    """Bare mincore with PROT_NONE: cannot fault data, including all-cold files.

    The calibration pool detaches its filemap perf events during this pass.
    CAP_FOWNER (or ownership) is required to avoid Linux's synthetic all-ones
    answer. The descriptor stays pinned until the identity has been checked.
    """
    mincore_permission(fd,os.fstat(fd))
    vector=np.zeros((size+PAGE-1)//PAGE,dtype=np.uint8)
    libc=ctypes.CDLL(None,use_errno=True)
    libc.mmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_long]
    libc.mmap.restype=ctypes.c_void_p
    libc.mincore.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_void_p]
    libc.munmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t]
    for first in range(0,len(vector),131072):
        length=min(131072*PAGE,size-first*PAGE)
        address=libc.mmap(None,length,0,1,fd,first*PAGE)
        if address==ctypes.c_void_p(-1).value:raise OSError(ctypes.get_errno(),'resident mmap failed')
        try:
            if libc.mincore(address,length,vector[first:].ctypes.data):
                raise OSError(ctypes.get_errno(),'resident mincore failed')
        finally:
            if libc.munmap(address,length):raise OSError(ctypes.get_errno(),'resident munmap failed')
    return vector


def probe_program(pid):
    if type(pid) is not int or pid<=0:raise ValueError('invalid query PID')
    return r'''
BEGIN { @context[0]=((uint64)0,(uint64)0,(uint64)0,(uint64)0,(uint64)0,(uint64)0,(uint64)0); printf("READY\n"); }
tracepoint:syscalls:sys_enter_mincore /pid == TARGET/ {
 $c=@context[0];
 if ($c.0 && tid==$c.1 && args->start==$c.2 && args->len==$c.3) { @active[tid]=$c.0; }
}
tracepoint:syscalls:sys_exit_mincore /pid == TARGET/ { delete(@active[tid]); delete(@pending[tid]); }
kprobe:filemap_get_entry /@active[tid]/ {
 $c=@context[0]; $m=(struct address_space *)arg0;
 if ($m->host->i_ino==$c.6 && $m->host->i_sb->s_dev==$c.5 &&
     arg1 >= $c.4 && arg1 < $c.4+($c.3+(uint64)4095)/(uint64)4096) { @pending[tid]=arg1+(uint64)1; }
}
kretprobe:filemap_get_entry /@active[tid] && @pending[tid]/ {
 $c=@context[0]; $i=@pending[tid]-(uint64)1; $v=(uint64)retval; $encoded=(uint64)0;
 if ($v & 3) { $encoded=((uint64)1<<62)|($v&0x7fffffffffffff); }
 else if ($v) {
  $base=*(uint64*)kaddr("vmemmap_base"); $f=(struct folio *)$v;
  if ($v >= $base && ($v-$base)%sizeof(struct page)==0 && $i >= $f->index) {
   $pfn=($v-$base)/sizeof(struct page)+$i-$f->index;
   $encoded=$pfn<=0x7fffffffffffff ? (((uint64)1<<63)|$pfn) : ((uint64)1<<61);
  } else { $encoded=((uint64)1<<61); }
 }
 @entries[$i-$c.4]=(@active[tid],$encoded); delete(@pending[tid]);
}
END { clear(@active); clear(@pending); clear(@entries); clear(@context); }
'''.replace('TARGET',str(pid))


class PfnBatchEntries(BatchEntries):
    """Drain a disarmed private result map straight into NumPy columns.

    Keeping old tokens in a persistent HASH map makes each tiny resident span
    rescan the largest previous chunk. Delete only this query's result entries
    while retrieving them; SnapshotCache's non-mutating reader is unchanged.
    """
    def __init__(self,lib,fd,info):
        super().__init__(lib,fd,info)
        self.drain=lib.bpf_map_lookup_and_delete_batch
        self.drain.argtypes=self.lookup.argtypes;self.drain.restype=ctypes.c_int

    def read(self,ordered,token):
        started=_query_clock();parts=[];total=0;calls=0
        if not np.array_equal(ordered,np.arange(len(ordered),dtype='<u8')):
            raise ValueError('host PFN batch requires contiguous chunk-relative keys')
        while True:
            count=ctypes.c_uint32(self.capacity);cursor=ctypes.c_uint64();calls+=1
            rc=self.drain(self.fd,None,ctypes.byref(cursor),self.keys.ctypes.data,
                self.values.ctypes.data,ctypes.byref(count),None)
            if rc not in (0,-errno.ENOENT) or count.value>self.capacity:
                raise RuntimeError(f'incomplete private PFN batch drain: {rc}, {count.value}')
            total+=count.value
            if total>self.capacity or (rc==0 and not count.value):
                raise RuntimeError('private PFN map changed while disarmed')
            keys=self.keys[:count.value];values=self.values[:count.value]
            selected=(values[:,0]==token)&(keys<len(ordered))
            parts.append((keys[selected].astype(np.intp),values[selected,1]))
            if rc==-errno.ENOENT:break
        self.last_statistics=dict(mode='batch-drain',returncode=rc,returned_entries=total,syscalls=calls)
        self.last_costs=dict(batch_lookup_and_filter=_query_cost(started))
        return (np.concatenate([p[0] for p in parts]),np.concatenate([p[1] for p in parts]))


class HostFilePfnQuery:
    version = VERSION
    row_bytes = 32

    def make_program(self):
        return probe_program(self.pid)

    def make_reader(self, info):
        return PfnBatchEntries(self.lib,self.mapfds['entries'],info)

    def make_rows(self,first,pages,vector,entries):
        rows=np.zeros((pages,4),dtype='<u8');rows[:,0]=np.arange(first,first+pages,dtype='<u8')
        rows[:,1]=np.ctypeslib.as_array(vector)&1
        if isinstance(entries,tuple):
            indices,codes=entries;rows[indices,2]=1;rows[indices,3]=codes
        elif entries:
            indices=np.fromiter(entries,dtype=np.intp,count=len(entries))
            rows[indices,2]=1;rows[indices,3]=np.fromiter(entries.values(),dtype='<u8',count=len(entries))
        return rows

    def summarize_rows(self,rows):
        return decode_rows(rows)

    def __init__(self,path,directory,*,expected_identity=None):
        self.path=None;self.directory=Path(directory);self.fd=None;self.tracer=None;self.mapfds={}
        self.token=0;self.raw_bytes=0;self.records=[];self.pid=os.getpid();self.tid=threading.get_native_id()
        self.lib=None;self.cleanup=None;self.perf_fds=[];self.program_fds={};self.query_events=[];self.reusable=False
        try:
            if path is not None:self.bind(path,expected_identity=expected_identity)
            if os.sysconf('SC_PAGE_SIZE')!=PAGE or os.uname().machine!='x86_64':
                raise ValueError('this query profile requires x86-64 and 4096-byte pages')
            self.kernel=kernel_identity(Path('/proc'),Path('/sys'))
            self.libc=ctypes.CDLL(None,use_errno=True)
            self.libc.mmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_long]
            self.libc.mmap.restype=ctypes.c_void_p
            self.libc.mincore.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_void_p]
            self.libc.munmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t]
            self.lib=ctypes.CDLL('libbpf.so.1',use_errno=True)
            self.lib.bpf_map_get_fd_by_id.argtypes=[ctypes.c_uint]
            self.lib.bpf_map_update_elem.argtypes=[ctypes.c_int,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_uint64]
        except BaseException:
            if self.fd is not None:os.close(self.fd);self.fd=None
            raise

    def bind(self,path,*,expected_identity):
        self._thread()
        fd=os.open(path,os.O_RDONLY|os.O_CLOEXEC|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (info.st_dev,info.st_ino)!=tuple(expected_identity):
                raise ValueError('pinned regular file differs from explicit device/inode')
            magic=filesystem_magic(fd)
            if magic in (0x01021994,0x958458f6):raise ValueError('TMPFS/hugetlb are separate, unsupported scopes')
            permission=self._permission(info,fd=fd)
        except BaseException:os.close(fd);raise
        if self.fd is not None:os.close(self.fd)
        self.fd=fd;self.path=Path(path);self.initial=file_identity(info)
        self.magic=magic;self.permission=permission

    def unbind(self):
        # Also used by the pool controller after joining every query task.
        if self.fd is not None:os.close(self.fd);self.fd=None

    def _permission(self,info,fd=None):
        host=permission_evidence();thread=mincore_permission(self.fd if fd is None else fd,info)
        if thread['basis']!='HOST_CAP_FOWNER':raise PermissionError('query thread lacks host CAP_FOWNER')
        return dict(host=host,thread=thread)

    def _thread(self):
        if (os.getpid(),threading.get_native_id())!=(self.pid,self.tid):
            raise ValueError('query belongs to another process/thread')

    def attach(self):
        self._thread()
        if self.tracer is not None:raise ValueError('owned tracer already started')
        (self.directory/'query.bt').write_text(self.make_program())
        try:
            with (self.directory/'query.stdout').open('x') as out,(self.directory/'query.stderr').open('x') as err:
                self.tracer=subprocess.Popen(['bpftrace','-q','-B','line',self.directory/'query.bt'],stdout=out,stderr=err,
                    env=probe_environment())
            deadline=time.monotonic()+20
            while 'READY' not in (self.directory/'query.stdout').read_text():
                if self.tracer.poll() is not None or time.monotonic()>=deadline:raise RuntimeError('owned host-file probe attach failed')
                time.sleep(.05)
            info={}
            for p in Path('/proc',str(self.tracer.pid),'fdinfo').iterdir():
                match=re.search(r'map_id:\s*(\d+)',p.read_text())
                if not match:continue
                detail=json.loads(subprocess.check_output(['bpftool','-j','map','show','id',match[1]],timeout=5))
                name=detail['name'].removeprefix('AT_')
                if name not in ('entries','context'):continue
                fd=self.lib.bpf_map_get_fd_by_id(int(match[1]))
                if fd<0:raise OSError('cannot open owned probe map')
                if name in self.mapfds:os.close(fd);raise ValueError('duplicate owned probe map name')
                self.mapfds[name]=fd;info[name]=detail
            if set(info)!={'entries','context'}:raise ValueError('owned probe maps missing')
            context=info['context']
            if (context.get('type'),context.get('bytes_key'),context.get('bytes_value'),context.get('flags'))!=('hash',8,56,0):
                raise ValueError('unsupported context map layout')
            self.batch=self.make_reader(info['entries'])
            self.map_info=info;self._context((0,)*7)
        except BaseException as error:
            try:self.close()
            except Exception as cleanup_error:error.add_note('owned probe cleanup also failed: '+repr(cleanup_error))
            raise

    def _context(self,value):
        key=ctypes.c_uint64(0);data=(ctypes.c_uint64*7)(*value)
        if self.lib.bpf_map_update_elem(self.mapfds['context'],ctypes.byref(key),data,0):
            raise RuntimeError('owned query context publication failed')

    def prepare_reuse(self):
        """Retain compiled programs/maps and own short-lived filemap attachments.

        bpftrace's BEGIN/READY can precede the final kprobe attachment. A known
        resident scratch page tests the actual return path before any census.
        Disabling a kprobe perf event leaves the kernel breakpoint installed.
        Transfer program/map FDs out of bpftrace instead: no recompilation is
        needed, and closing our filemap event FDs really removes the cold-scan
        overhead. The syscall tracepoints remain attached across milestones.
        """
        self._thread();scratch=self.directory/'ready.page'
        scratch.write_bytes(bytes(PAGE));info=scratch.stat()
        self.bind(scratch,expected_identity=(info.st_dev,info.st_ino))
        deadline=time.monotonic()+20
        try:
            while True:
                receipt,rows=self.query_chunk(0,1,persist=False)
                if receipt['raw_summary']['state_counts']=={'FOLIO_PRESENT_MINCORE_SET':1}:break
                if time.monotonic()>=deadline:raise RuntimeError('owned PFN probe readiness query failed')
                time.sleep(.05)
            programs=[p for p in json.loads(subprocess.check_output(['bpftool','-j','perf','show'],timeout=10))
                      if p['pid']==self.tracer.pid]
            if sorted(p['fd_type'] for p in programs)!=['kprobe','kretprobe','tracepoint','tracepoint']:
                raise RuntimeError('unexpected owned PFN attachment layout')
            pidfd=os.pidfd_open(self.tracer.pid)
            try:
                for program in programs:
                    if program['fd_type']=='tracepoint':
                        fd=self.libc.syscall(438,pidfd,program['fd'],0)  # x86-64 pidfd_getfd
                        if fd<0:raise OSError(ctypes.get_errno(),'cannot retain owned syscall event')
                        self.perf_fds.append(fd)
                    else:
                        if program.get('func')!='filemap_get_entry' or program.get('offset')!=0:
                            raise RuntimeError('unexpected PFN probe target')
                        fd=self.lib.bpf_prog_get_fd_by_id(program['prog_id'])
                        if fd<0:raise OSError(ctypes.get_errno(),'cannot retain compiled PFN program')
                        self.program_fds[program['fd_type']]=fd
            finally:os.close(pidfd)
            self.kprobe_type=int(Path('/sys/bus/event_source/devices/kprobe/type').read_text())
            if Path('/sys/bus/event_source/devices/kprobe/format/retprobe').read_text().strip()!='config:0':
                raise RuntimeError('unsupported kprobe PMU layout')
            self.tracer.send_signal(signal.SIGINT);self.tracer.wait(timeout=10)
            if self.tracer.returncode:raise RuntimeError('PFN compiler transfer failed')
            self.reusable=True;self._context((0,)*7)
            # Validate transferred programs on the actual query thread too.
            self.enable_events(True)
            try:
                receipt,_=self.query_chunk(0,1,persist=False)
                if receipt['raw_summary']['state_counts']!={'FOLIO_PRESENT_MINCORE_SET':1}:
                    raise RuntimeError('transferred PFN programs failed readiness query')
            finally:self.enable_events(False)
        finally:
            self.unbind();scratch.unlink()

    def enable_events(self,enabled):
        # Pool caller guarantees that no worker is querying during this change.
        if not enabled:
            for fd in self.query_events:os.close(fd)
            self.query_events.clear();return
        if self.query_events:return
        try:
            for kind,program in self.program_fds.items():
                # perf_event_attr v7 (128 bytes), x86-64 perf_event_open.
                attr=(ctypes.c_uint64*16)()
                attr[0]=self.kprobe_type|(ctypes.sizeof(attr)<<32)
                attr[1]=int(kind=='kretprobe');attr[2]=1;attr[5]=1  # disabled
                function=ctypes.create_string_buffer(b'filemap_get_entry')
                attr[7]=ctypes.addressof(function)
                fd=self.libc.syscall(298,ctypes.byref(attr),self.tid,-1,-1,8)
                if fd<0:raise OSError(ctypes.get_errno(),'owned PFN perf_event_open failed')
                self.query_events.append(fd)
                fcntl.ioctl(fd,0x40042408,program)  # PERF_EVENT_IOC_SET_BPF
                fcntl.ioctl(fd,0x2400,0)  # PERF_EVENT_IOC_ENABLE
        except BaseException:
            self.enable_events(False);raise

    def is_alive(self):
        return bool(self.program_fds and self.mapfds) if self.reusable else self.tracer is not None and self.tracer.poll() is None

    def query_chunk(self,first,pages,*,before_write=None,persist=True):
        self._thread();started=_query_clock();stages={}
        info=os.fstat(self.fd);before=file_identity(info)
        planned=list(chunks(first,pages,info.st_size))
        if len(planned)!=1:raise ValueError(f'one query chunk must be <={MAX_CHUNK_PAGES} pages')
        if before!=self.initial or file_identity(self.path.stat(follow_symlinks=False))!=before:
            raise ValueError('file/alias changed before query')
        if not self.is_alive():raise RuntimeError('owned probe is not live')
        if self.raw_bytes+pages*self.row_bytes>=RAW_BUDGET:raise ValueError('query records exceed strict 1 GiB budget')
        permission=self._permission(info);first,pages,length=planned[0]
        address=self.libc.mmap(None,length,0,1,self.fd,first*PAGE)  # PROT_NONE, MAP_SHARED; never touch.
        if address==ctypes.c_void_p(-1).value:raise OSError(ctypes.get_errno(),'query mmap failed')
        self.token+=1;token=self.token;rows=None
        try:
            # Kernel dev_t uses 20 minor bits, unlike userspace st_dev encoding.
            kdev=(os.major(info.st_dev)<<20)|os.minor(info.st_dev)
            self._context((token,self.tid,address,length,first,kdev,info.st_ino))
            try:
                vector=(ctypes.c_ubyte*pages)();t=_query_clock()
                if self.libc.mincore(address,length,vector):raise OSError(ctypes.get_errno(),'query mincore failed')
                stages['mincore']=_query_cost(t)
            finally:self._context((0,)*7)  # Disarm before map reads and any other query.
            t=_query_clock();entries=self.batch.read(np.arange(pages,dtype='<u8'),token)
            stages['map_read']=_query_cost(t)
            rows=self.make_rows(first,pages,vector,entries)
            t=_query_clock();summary=self.summarize_rows(rows);stages['decode']=_query_cost(t)
        finally:
            if self.libc.munmap(address,length):raise OSError(ctypes.get_errno(),'query munmap failed')
        after=file_identity(os.fstat(self.fd));alias_error=None
        try:alias_after=file_identity(self.path.stat(follow_symlinks=False))
        except OSError as exc:alias_after=None;alias_error=repr(exc)
        stable=before==after==alias_after;alive=self.is_alive()
        index=len(self.records);binary=f'chunk-{index:04}.bin'
        record=dict(version=self.version,token=token,first_page=first,pages=pages,mapping_length=length,
            query_thread=self.tid,query_process=self.pid,identity_before=before,identity_after=after,alias_after=alias_after,
            object_stable=stable,alias_after_error=alias_error,probe_alive_after=alive,
            permission=permission,bpf_lookup=self.batch.last_statistics,
            costs=_query_cost(started),stages=stages,binary=binary,raw_summary=summary,
            status='UNKNOWN_OBJECT_CHANGED' if not stable else summary['status'] if alive else 'UNKNOWN_PROBE_EXITED',
            accepted_pfn_union_bytes=summary['confirmed_pfn_union_bytes'] if stable and alive else None)
        if not persist:
            if not stable:raise ValueError('file changed during query; physical value unavailable')
            if not alive:raise RuntimeError('probe exited during query; physical value unavailable')
            return record,rows
        text=json.dumps(record,indent=2)+'\n';size=rows.nbytes+len(text.encode())
        if self.raw_bytes+size>=RAW_BUDGET:raise ValueError('query records exceed strict 1 GiB budget')
        if before_write is not None:before_write(size)
        with (self.directory/binary).open('xb') as f:rows.tofile(f)
        with (self.directory/f'chunk-{index:04}.json').open('x') as f:f.write(text)
        self.raw_bytes+=size;self.records.append(record)
        if not stable:raise ValueError('file changed during query; raw chunk retained, physical value unavailable')
        if not alive:raise RuntimeError('probe exited during query; raw chunk retained, physical value unavailable')
        return record

    def close(self):
        error=None
        try:
            self.enable_events(False)
            for fd in self.perf_fds:os.close(fd)
            self.perf_fds.clear()
            for fd in self.program_fds.values():os.close(fd)
            self.program_fds.clear()
            if self.tracer is not None and self.tracer.poll() is None:
                try:
                    fields=(Path('/proc')/str(self.tracer.pid)/'stat').read_text().rsplit(')',1)[1].split()
                    self.tracer_cpu_ns=int((int(fields[11])+int(fields[12]))*1e9/os.sysconf('SC_CLK_TCK'))
                except (OSError,ValueError,IndexError):self.tracer_cpu_ns=None
                self.tracer.send_signal(signal.SIGINT)
                try:self.tracer.wait(timeout=10)
                except subprocess.TimeoutExpired:self.tracer.kill();self.tracer.wait(timeout=5)
            self.cleanup=dict(tracer_returncode=self.tracer.returncode if self.tracer is not None else None,
                owned_tracer_exited=self.tracer is None or self.tracer.poll() is not None,
                compiled_programs_released=not self.program_fds,filemap_events_detached=not self.query_events,
                syscall_events_detached=not self.perf_fds,
                tracer_cpu_before_stop_ns=getattr(self,'tracer_cpu_ns',None))
        except BaseException as exc:error=exc
        finally:
            for fd in self.mapfds.values():os.close(fd)
            self.mapfds.clear()
            if self.fd is not None:os.close(self.fd);self.fd=None
            if self.cleanup is not None:self.cleanup['owned_map_fds_closed']=not self.mapfds
        if error is not None:raise error


def observe(path,expected,first,pages,output):
    output=Path(output);output.mkdir(parents=True,exist_ok=False);query=None;started=_query_clock()
    stage='pin_and_check_permission'
    result=dict(version=VERSION,status='FAIL',path=str(path),expected_identity=list(expected),
        first_page=first,pages=pages,page_size=PAGE,complete_file_physical_bytes=None,
        complete_sandbox_physical_bytes=None,snapshot_atomic=False,
        scope='one explicit ordinary disk file range; per-chunk PFNs, no cross-chunk instantaneous total',
        cross_sandbox_ownership='NOT_MEASURED',memory_charge_cgroup='NOT_MEASURED')
    try:
        query=HostFilePfnQuery(path,output,expected_identity=expected)
        stage='validate_range'
        planned=list(chunks(first,pages,query.initial['size']))  # Validate before attaching probes.
        result.update(identity=query.initial,kernel=query.kernel,permission=query.permission,filesystem_magic=query.magic)
        stage='attach_owned_probe';query.attach()
        for a,n,length in planned:
            stage='query_chunk_'+str(len(query.records));query.query_chunk(a,n)
        result.update(status='PARTIAL' if any(r['status']=='PARTIAL' for r in query.records) else 'OBSERVED_NONATOMIC')
    except Exception as exc:
        result.update(error=repr(exc),failed_stage=stage)
        (output/'failure.txt').write_text(traceback.format_exc())
    finally:
        if query is not None:
            try:query.close()
            except Exception as exc:result.update(status='FAIL',cleanup_error=repr(exc))
            result.update(chunks=query.records,raw_bytes=query.raw_bytes,cleanup=query.cleanup,
                map_info=getattr(query,'map_info',None),receive_buffer_bytes=getattr(getattr(query,'batch',None),'buffer_bytes',None))
        result['costs']=_query_cost(started)
        with (output/'result.json').open('x') as f:json.dump(result,f,indent=2);f.write('\n')
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--live-query',action='store_true');p.add_argument('--file',required=True,type=Path)
    p.add_argument('--expected-device',required=True,type=int);p.add_argument('--expected-inode',required=True,type=int)
    p.add_argument('--first-page',required=True,type=int);p.add_argument('--pages',required=True,type=int)
    p.add_argument('--output',required=True,type=Path)
    a=p.parse_args()
    if not a.live_query:p.error('explicit --live-query required; import/helpers do not collect')
    r=observe(a.file,(a.expected_device,a.expected_inode),a.first_page,a.pages,a.output)
    print('status='+r['status']+' result_dir='+str(a.output))
    return 1 if r['status']=='FAIL' else 0


if __name__=='__main__':raise SystemExit(main())
