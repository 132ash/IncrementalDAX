#!/usr/bin/env python3
"""Native mixed-cache guest commands; all content checks compare bytes."""
import argparse
import ctypes as C
import fcntl
import json
import mmap
import os
from pathlib import Path
import struct
import subprocess
import sys
import time
sys.path.insert(0, '/host/benchmarks/support')
from control_channel import guest_channel

ROOT = Path('/mnt/native-e2')
class Extent(C.Structure):
    _fields_ = [(k, C.c_uint64) for k in ('logical','offset','length','binding','generation')]
class Install(C.Structure):
    _fields_ = [('fd',C.c_int32),('count',C.c_uint32),('extents',C.c_uint64),('installed',C.c_uint64),('reserved',C.c_uint64)]

def cold_residency(fd):
    started=time.perf_counter_ns()
    size=os.fstat(fd).st_size
    with mmap.mmap(fd,size,access=mmap.ACCESS_COPY) as view:
        buffer=(C.c_char*size).from_buffer(view)
        try:
            vector=(C.c_ubyte*((size+4095)//4096))()
            if C.CDLL(None,use_errno=True).mincore(C.c_void_p(C.addressof(buffer)),C.c_size_t(size),vector):
                raise OSError(C.get_errno(),'guest mincore')
            resident=sum(bool(value&1) for value in vector)*4096
            if resident:raise RuntimeError(dict(guest_file_not_cold=resident))
            return dict(file_bytes=size,resident_bytes=resident,touched_pages=0,
                        elapsed_ns=time.perf_counter_ns()-started)
        finally:del buffer

def dump_ranges(path, flags):
    rows, cursor = [], 0
    with path.open('rb') as stream, open('/dev/idax-control','rb') as control:
        while True:
            values = (Extent * 8192)()
            request = Install(stream.fileno(), len(values), C.addressof(values), cursor, flags)
            fcntl.ioctl(control, 0xc020492e, request, True)
            rows.extend({k:getattr(e,k) for k,_ in Extent._fields_} for e in values[:request.count])
            cursor = request.installed
            if request.count < len(values):
                break
    return rows

def status(path):
    with path.open('rb') as stream, open('/dev/idax-control', 'rb') as control:
        data = bytearray(struct.pack('=iIQQ', stream.fileno(),0,0,0))
        fcntl.ioctl(control, 0xc018492a, data, True)
        shared,private=struct.unpack_from('=QQ',data,8)
        return dict(shared_pages=shared,private_pages=private)

def ranges(path):
    with path.open('rb') as stream, open('/dev/idax-control', 'rb') as control:
        data = bytearray(struct.pack('=iI6Q', stream.fileno(), 0, 0, 0, 0, 0, 0, 0))
        fcntl.ioctl(control, 0xc038492d, data, True)
    return dict(zip(('shared_pages', 'private_pages', 'ranges', 'singleton_ranges', 'range_bytes', 'xarray_bytes'),
        struct.unpack_from('=6Q', data, 8)))


def profile():
    with open('/dev/idax-control', 'rb') as control:
        data = bytearray(80)
        fcntl.ioctl(control, 0x8050492b, data, True)
    names = ('full_calls','cow_calls','prepare_ns','begin_ns','end_ns','alias_ns',
             'copy_ns','alloc_ns','total_ns','cow_ns')
    return dict(zip(names, struct.unpack('=10Q', data)))

def memmap():
    with open('/dev/idax-control', 'rb') as control:
        data=bytearray(48)
        fcntl.ioctl(control,0x80304928,data,True)
    return dict(zip(('capacity','registered_pages','page_sizeof','metadata_bytes','registrations','registration_ns'),struct.unpack('=6Q',data)))

def retired_memmap(timeout=10, diagnostic=False):
    started=time.monotonic_ns()
    history=[]
    deadline=time.monotonic()+timeout
    while True:
        retired=memmap()
        if diagnostic and (not history or history[-1]['registered_pages']!=retired['registered_pages']):
            history.append(dict(ns=time.monotonic_ns()-started,registered_pages=retired['registered_pages']))
        if retired['registered_pages']==0:
            if diagnostic: retired.update(retire_wait_ns=time.monotonic_ns()-started,retire_history=history)
            return retired
        if time.monotonic()>deadline:raise RuntimeError(dict(unreleased_memmap=retired,history=history))
        time.sleep(.02)

def locked_bytes():
    return next(int(line.split()[1])*1024 for line in Path('/proc/self/status').read_text().splitlines()
        if line.startswith('VmLck:'))

def lock_page(address,unlock=False):
    libc=C.CDLL(None,use_errno=True)
    function=libc.munlock if unlock else libc.mlock
    if function(C.c_void_p(address),C.c_size_t(4096)):
        error=C.get_errno()
        raise OSError(error,os.strerror(error))

def layout(path):
    size=path.stat().st_size
    extents=[]
    cursor=0
    skipped_unwritten=0
    with path.open('rb') as stream:
        while cursor<size:
            data=bytearray(32+256*56)
            struct.pack_into('=QQIIII',data,0,cursor,size-cursor,1,0,256,0)
            fcntl.ioctl(stream,0xc020660b,data,True)
            count=struct.unpack_from('=I',data,20)[0]
            entries=[struct.unpack_from('=QQQQQIIII',data,32+i*56) for i in range(count)]
            if not entries:
                break  # a sparse file can have no allocated written extents
            if any(e[5] & ~(1|0x800) for e in entries):
                return dict(bytes=size,extents=[],ordinary_flags=sorted({e[5] for e in entries}))
            for e in entries:
                if e[5]&0x800:
                    skipped_unwritten+=e[2]
                else:
                    extents.append(dict(logical=e[0],physical=e[1],length=e[2]))
            following=entries[-1][0]+entries[-1][2]
            assert following>cursor,(path,cursor,following)
            cursor=following
            if entries[-1][5]&1:
                break
    return dict(bytes=size,extents=extents,unwritten_bytes=skipped_unwritten)

def install(path, extents, handoff=False):
    values=(Extent*len(extents))(*(Extent(**e) for e in extents))
    with path.open('rb') as stream, open('/dev/idax-control','rb') as control:
        a=Install(stream.fileno(),len(values),C.addressof(values),0,int(handoff))
        fcntl.ioctl(control,0xc0204929,a,True)
    return dict(installed=a.installed,**status(path))

def diagnostic_probe(command,env,channel):
    with subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE,text=True,bufsize=1,env=env) as process:
        try:
            for stage in ('READY','FIRST_DONE'):
                marker=process.stdout.readline()
                if marker!=stage+'\n':
                    process.kill()
                    stdout,stderr=process.communicate()
                    raise RuntimeError(dict(expected_stage=stage,returncode=process.returncode,
                        stdout=marker+stdout,stderr=stderr))
                channel.send('PROBE_STAGE',dict(stage=stage))
                reply=channel.receive('PROBE_CONTINUE')
                if reply!=dict(stage=stage):raise RuntimeError(dict(unexpected_probe_continue=reply))
                process.stdin.write('CONTINUE\n');process.stdin.flush()
            stdout,stderr=process.communicate()
            return subprocess.CompletedProcess(command,process.returncode,stdout,stderr)
        except BaseException:
            if process.poll() is None:process.kill()
            process.communicate()
            raise

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mount-options',default='noatime')
    args=parser.parse_args()
    ROOT.mkdir(exist_ok=True)
    subprocess.run(['mount','-t','ext4','-o',args.mount_options,'/dev/vdb',str(ROOT)],check=True)
    channel=guest_channel()
    mounted=next(line.split()[3] for line in Path('/proc/mounts').read_text().splitlines() if line.split()[1]==str(ROOT))
    channel.send('READY',dict(kernel=os.uname().release,shared_device=Path('/dev/idax-control').exists(),
        mount_options=args.mount_options,effective_mount_options=mounted))
    held=None;ordinary=None
    while True:
        req=channel.receive('COMMAND');op=req['operation'];path=ROOT/req.get('file','shared')
        if op in ('freeze','thaw'):
            subprocess.run(['fsfreeze','-f' if op=='freeze' else '-u',str(ROOT)],check=True)
            result=dict(frozen=op=='freeze')
        elif op=='layout':result=layout(path)
        elif op=='install':result=install(path,req['extents'])
        elif op=='status':result=status(path)
        elif op=='memmap':result=memmap()
        elif op=='hold-before-install':
            assert ordinary is None and path.stat().st_size==8*4096
            assert status(path)['shared_pages']==0
            fd=os.open(path,os.O_RDWR)
            try:
                mapped=mmap.mmap(fd,0,flags=mmap.MAP_SHARED,prot=mmap.PROT_READ|mmap.PROT_WRITE)
            finally:
                os.close(fd)
            assert mapped[:]==b'Q'*(8*4096)
            address=C.addressof(C.c_char.from_buffer(mapped))
            before_lock=locked_bytes()
            lock_page(address)
            assert locked_bytes()==before_lock+4096
            ordinary=dict(mapping=mapped,address=address,before_lock=before_lock)
            result=dict(bytes=8*4096,locked_bytes=locked_bytes(),lock_delta_bytes=4096,cache=status(path))
        elif op=='check-after-install':
            assert ordinary is not None
            mapped=ordinary['mapping']
            before=status(path)
            assert before==dict(shared_pages=8,private_pages=0),before
            assert locked_bytes()==ordinary['before_lock']+4096
            assert mapped[:4096]==b'Q'*4096
            first=status(path)
            assert first['private_pages']>=1 and first['shared_pages']+first['private_pages']==8,first
            assert locked_bytes()==ordinary['before_lock']+4096
            assert mapped[:]==b'Q'*(8*4096) and path.read_bytes()==b'Q'*(8*4096)
            complete=status(path)
            assert complete==dict(shared_pages=7,private_pages=1),complete
            during_lock=locked_bytes()
            assert during_lock==ordinary['before_lock']+4096
            lock_page(ordinary['address'],unlock=True)
            after_lock=locked_bytes()
            assert after_lock==ordinary['before_lock']
            mapped.close();ordinary=None
            Path('/proc/sys/vm/drop_caches').write_text('3\n')
            result=dict(before=before,after_first_page=first,after_complete_read=complete,
                verified_bytes=8*4096,locked_bytes=during_lock,lock_delta_bytes=4096,
                unlocked_bytes=after_lock,retired=retired_memmap())
        elif op=='inode-reclaim':
            assert held is None
            before=status(path)
            assert before==dict(shared_pages=8,private_pages=0),before
            os.sync()
            Path('/proc/sys/vm/drop_caches').write_text('2\n')
            after=status(path)
            assert after['shared_pages']==0,after
            assert path.read_bytes()==b'Q'*(8*4096)
            retired=retired_memmap()
            result=dict(before=before,after=after,verified_bytes=8*4096,retired=retired)
            Path('/proc/sys/vm/drop_caches').write_text('3\n')
        elif op=='probe':
            before=status(path) if req.get('native') else None
            diagnostic=req.get('diagnostic',False) and req.get('native')
            if diagnostic:
                Path('/sys/module/native_cache/parameters/profile').write_text('Y')
                counters=profile()
            env=dict(os.environ,IDAX_PROBE_PIN='1')
            if req.get('native'):env['IDAX_PROBE_NATIVE']='1'
            env.pop('IDAX_PROBE_HOST_DIAGNOSTIC',None)
            command=['/host/build/native-cache-probe',str(path),req['mode']]
            try:
                if req.get('diagnostic') and req.get('host_diagnostic') and req['mode']!='semantics':
                    env['IDAX_PROBE_HOST_DIAGNOSTIC']='1'
                    r=diagnostic_probe(command,env,channel)
                else:
                    r=subprocess.run(command,capture_output=True,text=True,env=env)
                if r.returncode:raise RuntimeError(dict(returncode=r.returncode,stdout=r.stdout,stderr=r.stderr))
                result=dict(json.loads(r.stdout),before=before,after=status(path) if req.get('native') else None)
                if diagnostic:result['profile']={key:value-counters[key] for key,value in profile().items()}
            finally:
                if diagnostic:Path('/sys/module/native_cache/parameters/profile').write_text('N')
        elif op=='hold':
            fd=os.open(path,os.O_RDWR);held=mmap.mmap(fd,0,flags=mmap.MAP_SHARED,prot=mmap.PROT_READ|mmap.PROT_WRITE);os.close(fd)
            assert held[:]==b'Q'*len(held)
            result=dict(bytes=len(held),**status(path))
        elif op=='change':
            fd=os.open(path,os.O_RDWR)
            assert os.pwrite(fd,b'R'*4096,0)==4096
            assert os.pwrite(fd,b'S'*71,4096+17)==71
            os.fsync(fd);os.close(fd)
            expected=b'R'*4096+b'Q'*17+b'S'*71+b'Q'*(len(held)-4096-88)
            assert held[:]==expected and path.read_bytes()==expected
            result=status(path)
        elif op=='unchanged':
            assert held[:]==b'Q'*len(held) and path.read_bytes()==b'Q'*len(held)
            result=dict(unchanged=True,**status(path))
        elif op=='stop':
            if ordinary is not None:
                lock_page(ordinary['address'],unlock=True)
                ordinary['mapping'].close();ordinary=None
            if held is not None:held.close()
            subprocess.run(['umount',str(ROOT)],check=True)
            retired=None
            if Path('/dev/idax-control').exists():
                retired=retired_memmap()
            channel.send('RESULT',dict(stopped=True,retired=retired));return
        else:raise ValueError(op)
        channel.send('RESULT',result)

if __name__=='__main__':main()
