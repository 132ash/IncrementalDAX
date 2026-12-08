"""Observe paused FC groups without reading cold workload file data."""
import array
import ctypes as C
import http.client
import json
import mmap
import os
from pathlib import Path
import socket

PAGE=4096
PFN=(1<<55)-1
PRESENT=1<<63


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self,path):super().__init__('localhost',timeout=15);self.path=path
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX);self.sock.settimeout(self.timeout);self.sock.connect(str(self.path))


def api(directory,method,path,body=None):
    connection=UnixHTTP(directory/'firecracker.socket')
    try:
        connection.request(method,path,body=None if body is None else json.dumps(body),headers={'Content-Type':'application/json'})
        response=connection.getresponse();data=response.read()
        if response.status not in (200,204):raise RuntimeError(data.decode())
        return json.loads(data) if data else None
    finally:connection.close()


def pagemap(fd,address,length):
    result=set()
    for offset in range(address//PAGE*8,(address+length)//PAGE*8,1<<20):
        size=min(1<<20,(address+length)//PAGE*8-offset)
        data=os.pread(fd,size,offset)
        if len(data)!=size:raise RuntimeError('short pagemap read')
        values=array.array('Q');values.frombytes(data)
        result.update(v&PFN for v in values if v&PRESENT and v&PFN)
    return result


def process_pages(pid):
    pages=set()
    with open(f'/proc/{pid}/pagemap','rb',buffering=0) as stream:
        for line in Path(f'/proc/{pid}/maps').read_text().splitlines():
            fields=line.split(maxsplit=5);start,end=(int(x,16) for x in fields[0].split('-'))
            if start>=1<<63 or fields[1][0]!='r':continue
            # The unbacked aperture reservation has no PTEs. Bound source-file
            # mappings always have a real inode and are included below.
            if fields[1]=='r--p' and fields[4]=='0' and end-start>=1<<30:continue
            pages.update(pagemap(stream.fileno(),start,end-start))
    return pages


def resident_file(path):
    """mincore first; touch only already resident pages, never warm cold data."""
    size=Path(path).stat().st_size
    if not size:return set()
    with open(path,'rb') as file,mmap.mmap(file.fileno(),size,access=mmap.ACCESS_COPY) as mapping:
        mapping.madvise(mmap.MADV_RANDOM)
        buffer=(C.c_char*size).from_buffer(mapping);address=C.addressof(buffer)
        try:
            present=(C.c_ubyte*((size+PAGE-1)//PAGE))()
            if C.CDLL(None).mincore(C.c_void_p(address),C.c_size_t(size),present):raise OSError('mincore failed')
            with open('/proc/self/pagemap','rb',buffering=0) as pm:
                pages=set()
                for n,bit in enumerate(present):
                    if bit&1:
                        _=mapping[n*PAGE]
                        value=int.from_bytes(os.pread(pm.fileno(),8,(address//PAGE+n)*8),'little')
                        if not value&PRESENT or not value&PFN:raise RuntimeError('resident PFN unavailable')
                        pages.add(value&PFN)
                return pages
        finally:del buffer


def backing_files(configs):
    paths={}
    def add(path,kind):
        path=Path(path);st=path.stat();paths.setdefault((st.st_dev,st.st_ino),(path,kind))
    for config in configs:
        config=Path(config)
        # Restore inputs become stale after checkpoint; current native roots
        # enumerate the live aliases and must still fail if a source is missing.
        if config.parent.name=='idax-restored' and (config.parent.parent/'native/image.json').is_file():
            continue
        def resolved(path):
            value=Path(path)
            return value if value.is_absolute() else (config.parent/value).resolve()
        value=json.loads(Path(config).read_text())
        if value.get('nativeIndex'):
            root=json.loads(resolved(value['nativeIndex']).read_text());add(resolved(value['nativeIndex']),'index')
            for name,kind in [('sources','body'),('nodes','index')]:
                for row in root[name]:
                    if row:add(row['path'],kind)
        else:
            for lower in value.get('lowers',[]):
                if lower.get('file'):add(resolved(lower['file']),'ram' if 'mem' in str(config) else 'body')
        for key in ('data','index'):
            if value.get('upper',{}).get(key):add(resolved(value['upper'][key]),'body' if key=='data' else 'index')
    return paths


def measure(instances,cgroup,configs):
    """instances contain pid, work, and the guest read-only cache census."""
    paused=[]
    try:
        for row in instances:
            row['regions']=api(row['work'],'GET','/vm/guest-memory-regions')
            assert len(row['regions'])==1 and row['regions'][0]['size']<=3<<30,'M1 workload observer expects low DRAM'
            api(row['work'],'PATCH','/vm',{'state':'Paused'});paused.append(row)
        union=set();regular=set();processes=[]
        for value in (cgroup/'cgroup.procs').read_text().split():
            pid=int(value)
            try:pages=process_pages(pid)
            except (FileNotFoundError,ProcessLookupError):continue
            union.update(pages);processes.append(dict(pid=pid,resident_pfn_bytes=len(pages)*PAGE))
        for row in instances:
            base=row['regions'][0]['base_host_virt_addr']
            with open(f"/proc/{row['pid']}/pagemap",'rb',buffering=0) as stream:
                for first,count in row['cache']['regular_file_ranges']:
                    regular.update(pagemap(stream.fileno(),base+first*PAGE,count*PAGE))
        body=set();index=set();other=set();files=[];io=[]
        backing=backing_files(configs)
        for process in processes:
            pid=process['pid']
            executable=os.readlink(f'/proc/{pid}/exe')
            if not executable.endswith(('idax-native','uvm-ublk-daemon')):continue
            for fd in Path(f'/proc/{pid}/fd').iterdir():
                try:
                    st=fd.stat();entry=backing.get((st.st_dev,st.st_ino))
                    if not entry or entry[1]!='body':continue
                    flags=next(line.split()[1] for line in Path(f'/proc/{pid}/fdinfo/{fd.name}').read_text().splitlines() if line.startswith('flags:'))
                    direct=bool(int(flags,8)&os.O_DIRECT)
                    io.append(dict(pid=pid,path=str(entry[0]),flags=flags,direct=direct))
                    assert direct,('body FD is not O_DIRECT',pid,str(entry[0]),flags)
                except FileNotFoundError:continue
        assert io,'no backend body FD observed'
        for identity,(path,kind) in backing.items():
            pages=resident_file(path);union.update(pages)
            (body if kind=='body' else index if kind=='index' else other).update(pages)
            files.append(dict(path=str(path),kind=kind,device=identity[0],inode=identity[1],resident_bytes=len(pages)*PAGE))
        return dict(physical_union_bytes=len(union)*PAGE,file_cache_union_bytes=len(regular|body)*PAGE,
            regular_guest_cache_bytes=len(regular)*PAGE,source_body_cache_bytes=len(body)*PAGE,
            source_index_cache_bytes=len(index)*PAGE,body_io_fds=io,cgroup_memory_peak_bytes=int((cgroup/'memory.peak').read_text()),
            cgroup_memory_current_bytes=int((cgroup/'memory.current').read_text()),files=files,processes=processes,
            scope='L1 host PFN union: cgroup processes plus resident runtime backing; file cache = guest regular-file cache plus rootfs source bodies')
    finally:
        for row in reversed(paused):api(row['work'],'PATCH','/vm',{'state':'Resumed'})
