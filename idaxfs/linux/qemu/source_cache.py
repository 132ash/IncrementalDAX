"""Reclaim unmapped immutable source windows across all active VM mappings."""
import ctypes as C
import mmap
import os
from pathlib import Path
import struct
import threading
import time

PAGE=4096
WINDOW=2<<20


def merge(rows):
    result=[]
    for begin,end in sorted(rows):
        if result and begin<=result[-1][1]:result[-1][1]=max(end,result[-1][1])
        elif begin<end:result.append([begin,end])
    return result


def residency(fd,size):
    if not size:return 0,[]
    with mmap.mmap(fd,size,access=mmap.ACCESS_COPY) as view:
        buf=(C.c_char*size).from_buffer(view)
        try:
            vec=(C.c_ubyte*((size+PAGE-1)//PAGE))()
            if C.CDLL(None).mincore(C.c_void_p(C.addressof(buf)),C.c_size_t(size),vec):raise OSError('source mincore')
            data=bytes(vec)
            windows=[(n*PAGE,(n+WINDOW//PAGE)*PAGE) for n in range(0,len(data),WINDOW//PAGE)
                     if data[n:n+WINDOW//PAGE].count(1)]
            return data.count(1)*PAGE,windows
        finally:del buf


def protected_windows(pids,identities):
    protected={key:[] for key in identities}
    binary=Path(__file__).resolve().parents[2]/'build/source-windows.so'
    helper=C.CDLL(str(binary)) if binary.exists() else None
    if helper:
        helper.idax_source_windows.argtypes=[C.c_int,C.c_uint64,C.c_uint64,C.c_uint64,C.c_void_p,C.c_size_t]
        helper.idax_source_windows.restype=C.c_int
    for pid in pids:
        try:
            lines=Path(f'/proc/{pid}/maps').read_text().splitlines()
            with open(f'/proc/{pid}/pagemap','rb',buffering=0) as pm:
                for line in lines:
                    fields=line.split(maxsplit=5)
                    key=(os.makedev(*(int(x,16) for x in fields[3].split(':'))),int(fields[4]))
                    if key not in protected:continue
                    start,end=(int(x,16) for x in fields[0].split('-'));offset=int(fields[2],16)
                    if helper:
                        count=(offset+end-start+WINDOW-1)//WINDOW
                        windows=(C.c_ubyte*count)()
                        result=helper.idax_source_windows(pid,start,end-start,offset,windows,count)
                        if result:raise OSError(-result,'source pagemap')
                        protected[key].extend((n*WINDOW,(n+1)*WINDOW) for n,value in enumerate(windows) if value)
                        continue
                    previous=-1
                    for address in range(start,end,PAGE*8192):
                        size=min(PAGE*8192,end-address)
                        data=os.pread(pm.fileno(),size//PAGE*8,address//PAGE*8)
                        if len(data)!=size//PAGE*8:raise ProcessLookupError(pid)
                        for n,(value,) in enumerate(struct.iter_unpack('Q',data)):
                            if value&(1<<63):
                                window=(offset+address-start+n*PAGE)//WINDOW*WINDOW
                                if window!=previous:protected[key].append((window,window+WINDOW));previous=window
        except (FileNotFoundError,ProcessLookupError):continue
    return {key:merge(rows) for key,rows in protected.items()}


class SourceCache:
    def __init__(self,sessions,background=False):
        self.sessions=sessions;self.rows=[];self.lock=threading.Lock();self.event=threading.Event();self.error=None
        self.thread=None;self.last_input=None
        if background:
            self.thread=threading.Thread(target=self.loop,daemon=True);self.thread.start()

    def reclaim(self,label='phase',limit=None):
        with self.lock:
            started=time.perf_counter_ns();cpu=time.thread_time_ns()
            read_sectors=sum(int(p.read_text().split()[2]) for p in Path('/sys/class/block').glob('vd?/stat'))
            input_state=(read_sectors,len(self.sessions))
            if self.last_input==input_state:
                result=dict(label=label,start_ns=started,end_ns=time.perf_counter_ns(),elapsed_ns=time.perf_counter_ns()-started,
                    cpu_ns=time.thread_time_ns()-cpu,sources=[],released_bytes=0,skipped_unchanged_input=True)
                self.rows.append(result);return result
            self.last_input=input_state
            pids=[];files={}
            for session in list(self.sessions):
                if not session.guest or session.guest.vm.process.poll() is not None:continue
                pids.append(session.guest.vm.process.pid)
                # Paths are verified against inode identity after open. Sources
                # from children share these sealed files; current upper is excluded.
                for path in [session.packed/'base.data',*session.work.rglob('*.data')]:
                    try:
                        st=path.stat()
                        if st.st_mode&0o222:continue
                        files[(st.st_dev,st.st_ino)]=path
                    except FileNotFoundError:continue
            protected=protected_windows(pids,files)
            results=[];requested=0;pending=False
            for key,path in files.items():
                with path.open('rb') as stream:
                    st=os.fstat(stream.fileno())
                    if (st.st_dev,st.st_ino)!=key:continue
                    before,candidates=residency(stream.fileno(),st.st_size);cursor=0;offered=0
                    occupied=protected[key];position=0
                    for begin,end in candidates:
                        if end>st.st_size:continue
                        while position<len(occupied) and occupied[position][1]<=begin:position+=1
                        if position<len(occupied) and occupied[position][0]<end:continue
                        if limit is not None and requested+end-begin>limit:
                            pending=True;break
                        os.posix_fadvise(stream.fileno(),begin,end-begin,os.POSIX_FADV_DONTNEED)
                        requested+=end-begin;offered+=end-begin
                    after,_=residency(stream.fileno(),st.st_size)
                    results.append(dict(device=key[0],inode=key[1],before_bytes=before,after_bytes=after,
                        released_bytes=before-after,offered_bytes=offered,protected_bytes=sum(e-b for b,e in protected[key])))
            if pending:self.last_input=None
            result=dict(label=label,start_ns=started,end_ns=time.perf_counter_ns(),elapsed_ns=time.perf_counter_ns()-started,cpu_ns=time.thread_time_ns()-cpu,
                budget_exhausted=pending,sources=results,released_bytes=sum(r['released_bytes'] for r in results))
            self.rows.append(result)
            return result

    def loop(self):
        while not self.event.wait(1):
            try:self.reclaim('running',256<<20)
            except BaseException as error:self.error=repr(error);self.event.set()

    def close(self):
        self.event.set()
        if self.thread:self.thread.join()
        if self.error:raise RuntimeError(self.error)
        return self.rows
