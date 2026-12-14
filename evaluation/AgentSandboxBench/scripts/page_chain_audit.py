"""Opt-in bounded file-offset → guest-PA → host-VA → PFN checks on owned VMs."""
import json
import os
from pathlib import Path
import socket
import struct
import time

from host_sandbox_monitor import UnixHTTP,identity

PAGE=4096
GUEST_PROBE=r'''import ctypes,json,os,struct
path=PATH;limit=LIMIT
fd=os.open(path,os.O_RDONLY);size=os.fstat(fd).st_size;length=min(size//4096,limit)*4096
if not length:raise ValueError('audit file needs at least one full page')
c=ctypes.CDLL(None,use_errno=True);c.mmap.restype=ctypes.c_void_p
c.mmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_long]
c.munmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t]
a=c.mmap(None,length,1,1,fd,0)
if a==ctypes.c_void_p(-1).value:raise OSError(ctypes.get_errno(),'audit mmap')
try:
 pm=os.open('/proc/self/pagemap',os.O_RDONLY);pages=[]
 try:
  for offset in range(0,length,4096):
   head=list(ctypes.string_at(a+offset,16))
   entry,=struct.unpack('<Q',os.pread(pm,8,(a+offset)//4096*8))
   if not entry>>63 or not entry&((1<<55)-1):raise ValueError('guest file PFN unavailable')
   pages.append(dict(offset=offset,gpa=(entry&((1<<55)-1))*4096,head=head))
 finally:os.close(pm)
 print(json.dumps(dict(path=path,file_bytes=size,observed_bytes=length,pages=pages)))
finally:c.munmap(a,length);os.close(fd)
'''


def control(path,request):
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(30);stream.connect(str(path));stream.sendall((json.dumps(request)+'\n').encode())
        with stream.makefile('rb') as reader:value=json.loads(reader.readline(8<<20))
    if 'error' in value:raise RuntimeError(value['error'])
    return value


def vm_api(vm,method,path,body=None):
    connection=UnixHTTP(vm['api_socket'])
    try:
        connection.request(method,path,None if body is None else json.dumps(body),headers={'Content-Type':'application/json'})
        response=connection.getresponse();data=response.read()
        if response.status not in (200,204):raise RuntimeError('owned Firecracker audit API failed')
        return json.loads(data) if data else None
    finally:connection.close()


def coordinates(page,mappings,memory_mib,dax=None):
    gpa=page['gpa'];size=memory_mib*2**20;low=min(size,3*2**30)
    ranges=[(0,low)]+([(2**32,size-low)] if size>low else [])
    if len(mappings)!=len(ranges) or [m['size'] for m in mappings]!=[n for _,n in ranges]:
        raise ValueError('unattested guest RAM layout')
    if dax and dax['state']['aperture']<=gpa<dax['state']['aperture']+dax['state']['capacity']:
        offset=gpa-dax['state']['aperture'];hva=dax['hva']+offset
        bindings=[b for b in dax['state']['bindings'] if b]
        windows=[w for w in dax['state']['windows'].values() if w['offset']<=offset<w['offset']+w['length']]
        if windows:
            if len(windows)!=1:raise ValueError('overlapping DAX windows')
            window=windows[0];binding=next(b for b in bindings if b['index']==window['index'])
            source=window['source']+offset-window['offset']
        else:
            choices=[b for b in bindings if b['offset']<=offset<b['offset']+b['length']]
            if len(choices)!=1:raise ValueError('unbound DAX guest address')
            binding=choices[0];source=offset
        return dict(hva=hva,kind='DAX',source_device=binding['device'],source_inode=binding['inode'],
                    source_index=binding['index'],source_offset=binding['file_offset']+source-binding['offset'])
    for mapping,(guest,length) in zip(mappings,ranges):
        if guest<=gpa<guest+length:return dict(hva=mapping['base_host_virt_addr']+gpa-guest,kind='ordinary_guest_ram')
    raise ValueError('guest address outside registered RAM/DAX regions')


async def collect(backend,output):
    output=Path(output);output.mkdir(parents=True,exist_ok=True);records=[];paused_ns=0
    limit=backend.session.target.get('page_audit_pages',64)
    if type(limit) is not int or not 1<=limit<=16384:raise ValueError('page audit bound must be 1..16384 pages/file')
    for sid,workload in list(backend.live.items()):
        vm=backend.session.binding.resolve(sid);pid=vm['pid'];before=identity(pid)
        paths=backend.session.target.get('page_audit_paths',{}).get(workload['spec']['task_id'],['/usr/bin/python3'])
        if not paths:raise ValueError('audit needs explicit nonempty probe paths')
        for index,path in enumerate(paths):
            raw=await backend.command('exec',sid,'--','python3','-c',GUEST_PROBE.replace('PATH',repr(path),1).replace('LIMIT',str(limit),1))
            view=json.loads(raw['stdout']);mappings=vm_api(vm,'GET','/vm/guest-memory-regions')
            socket_path=Path('/proc')/str(pid)/'cwd/idax.sock'
            dax=control(socket_path,dict(op='query')) if socket_path.exists() else None
            began=time.monotonic_ns()
            vm_api(vm,'PATCH','/vm',dict(state='Paused'))
            try:
                with open(f'/proc/{pid}/pagemap','rb',buffering=0) as pm,open(f'/proc/{pid}/mem','rb',buffering=0) as mem:
                    for page in view['pages']:
                        page.update(coordinates(page,mappings,workload['spec']['memory_mib'],dax))
                        entry,=struct.unpack('<Q',os.pread(pm.fileno(),8,page['hva']//PAGE*8))
                        if not entry>>63 or not entry&((1<<55)-1):raise ValueError('host PFN unavailable')
                        page['host_pfn']=entry&((1<<55)-1)
                        if list(os.pread(mem.fileno(),16,page['hva']))!=page['head']:raise ValueError('guest/host probe head bytes differ')
                if identity(pid)!=before or not backend.session.binding.owned(pid):raise ValueError('audit VM ownership changed')
            finally:
                vm_api(vm,'PATCH','/vm',dict(state='Resumed'));paused_ns+=time.monotonic_ns()-began
            dest=output/(sid+f'-{index}.json');dest.write_text(json.dumps(view)+'\n')
            records.append(dict(sandbox_id=sid,path=path,pages=len(view['pages']),evidence=str(dest)))
    return dict(status='PASS' if records else 'NO_LIVE_VMS',files=records,monitor_pause_ns=paused_ns,
                scope='bounded per-file probe; first 16 bytes compared at each offset/GPA/HVA/PFN; audit touches selected file pages, never included in light/calibrated timing')
