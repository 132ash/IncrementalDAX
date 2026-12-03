#!/usr/bin/env python3
"""E2 native mixed-cache semantics and paired first-COW measurements."""
import argparse
import array
import csv
import fcntl
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
from native_e1 import ROOT, Guest, Native, OverlayBD, run, save

CASES=[('plain','plain'),('mmap','mmap'),('store','store'),('semantics','semantics')]

def selected_cases(semantics_only):
    return [('semantics','semantics')] if semantics_only else CASES

def guest_script(args):
    return 'native_e2_guest.py --mount-options '+shlex.quote(args.mount_options)

def qemu_counters(pid):
    fields=Path(f'/proc/{pid}/stat').read_text().rsplit(') ',1)[1].split()
    return dict(minor_faults=int(fields[7]),major_faults=int(fields[9]),
        user_ticks=int(fields[11]),system_ticks=int(fields[12]))

def probe(guest,name,mode,native,diagnostic):
    arguments=dict(file=name,mode=mode,native=native,diagnostic=diagnostic)
    if not diagnostic or mode=='semantics':return guest.call('probe',**arguments)
    channel=guest.channel
    channel.send('COMMAND',dict(operation='probe',host_diagnostic=True,**arguments))
    samples=[]
    for stage in ('READY','FIRST_DONE'):
        message=channel.receive('PROBE_STAGE')
        if message!=dict(stage=stage):raise RuntimeError(dict(expected_probe_stage=stage,received=message))
        samples.append(qemu_counters(guest.vm.process.pid))
        channel.send('PROBE_CONTINUE',dict(stage=stage))
    row=channel.receive('RESULT')
    delta={key:samples[1][key]-value for key,value in samples[0].items()}
    hz=os.sysconf('SC_CLK_TCK')
    delta.update(qemu_pid=guest.vm.process.pid,clock_ticks_per_second=hz,
        user_cpu_ns=delta['user_ticks']*1_000_000_000//hz,
        system_cpu_ns=delta['system_ticks']*1_000_000_000//hz,
        cpu_ns=(delta['user_ticks']+delta['system_ticks'])*1_000_000_000//hz)
    row['host_first_delta']=delta
    return row

def cleanup_step(errors,stage,action):
    try:action()
    except Exception as error:errors.append(dict(stage=stage,type=type(error).__name__,error=str(error)))

def preserve_logs(work,output,label,errors):
    for path in work.rglob('*.log'):
        name='-'.join(path.relative_to(work).parts)
        cleanup_step(errors,f'preserve {name}',lambda:shutil.copy2(path,output/f'error-{label}-{name}'))

def close_runtime(work,output,label,guests,backends):
    failed=sys.exc_info()[0] is not None
    errors=[]
    for index,guest in enumerate(guests):
        cleanup_step(errors,f'guest {index}',guest.close)
    for index,backend in enumerate(backends):
        cleanup_step(errors,f'backend {index}',backend.close)
    for index,guest in enumerate(guests):
        if getattr(guest,'lightweight_features',{}).get('prefault_profile') is True:
            cleanup_step(errors,f'prefault profile {index}',
                lambda guest=guest,index=index:shutil.copy2(guest.vm.log,output/f'{label}-vm-{index}-prefault.log'))
    if failed or errors:preserve_logs(work,output,label,errors)
    before=len(errors)
    cleanup_step(errors,'remove runtime',lambda:run('sudo','-n','rm','-rf','--',work))
    if len(errors)>before:preserve_logs(work,output,label,errors)
    save(output/f'{label}-cleanup.json',dict(runtime_removed=not work.exists(),errors=errors))
    if errors and not failed:raise RuntimeError(dict(cleanup_errors=errors))

def check_kernel(guest):
    log=guest.vm.log.read_text(errors='replace')
    failures=re.findall(r'^.*(?:BUG:|WARNING:|KASAN:|possible circular locking|kernel panic|Kernel panic|Oops:).*$' ,log,re.M)
    if failures:raise RuntimeError(dict(kernel_diagnostics=failures))

def receive_sources(backend,offset,length):
    fds=[]
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(60)
            sock.connect(str(backend.directory/'control.sock'))
            sock.sendall((json.dumps(dict(operation='sources',offset=offset,length=length))+'\n').encode())
            data,ancillary,flags,_=sock.recvmsg(1<<20,socket.CMSG_SPACE(253*4),socket.MSG_CMSG_CLOEXEC)
            for level,kind,payload in ancillary:
                if level==socket.SOL_SOCKET and kind==socket.SCM_RIGHTS:
                    values=array.array('i');values.frombytes(payload[:len(payload)//4*4]);fds.extend(values)
            if flags&socket.MSG_CTRUNC:raise RuntimeError('truncated source descriptors')
            while not data.endswith(b'\n'):
                chunk=sock.recv(1<<20)
                if not chunk:raise RuntimeError('short source reply')
                data+=chunk
            result=json.loads(data)
            if 'error' in result:raise RuntimeError(result['error'])
            if len(fds)!=len(result['sources']):raise RuntimeError('descriptor count mismatch')
            for fd,source in zip(fds,result['sources']):
                st=os.fstat(fd)
                assert (st.st_dev,st.st_ino)==(source['device'],source['inode'])
                assert fcntl.fcntl(fd,fcntl.F_GETFL)&os.O_ACCMODE==os.O_RDONLY
            return result,fds
    except BaseException:
        for fd in fds:os.close(fd)
        raise

def install(backend,guest,name):
    guest.call('freeze')
    try:
        return install_frozen(backend,guest,name)
    finally:
        guest.call('thaw')

def install_frozen(backend,guest,name):
    layout=guest.call('layout',file=name)
    extents=[]
    for extent in layout['extents']:
        result,fds=receive_sources(backend,extent['physical'],extent['length'])
        try:
            for row in result['runs']:
                if row['kind']!='immutable':continue
                source=result['sources'][row['source']]
                assert source['readonly_mode'], 'sealed fixture must be read-only'
                manager=guest.vm.manager
                manager._refresh()
                index,offset=manager._allocate(row['length'],alignment=2<<20)
                generation=manager.generations.get(index,0)+1
                fd=fds[row['source']]
                fcntl.flock(fd,fcntl.LOCK_SH)
                guest.vm.qmp.execute('getfd',{'fdname':'native-source'},fd)
                guest.vm.qmp.execute('getfd',{'fdname':'native-lease'},fd)
                guest.vm.qmp.execute('x-idax-bind',dict(index=index,generation=generation,
                    layer=source['inode'],offset=offset,length=row['length'],
                    **{'file-offset':row['file_offset'],'fdname':'native-source','lease-fdname':'native-lease'}))
                extents.append(dict(logical=extent['logical']+row['logical']-extent['physical'],
                    offset=offset,length=row['length'],binding=index,generation=generation))
        finally:
            for fd in fds:os.close(fd)
    assert sum(e['length'] for e in extents)==layout['bytes'], (name,layout,extents)
    return guest.call('install',file=name,extents=extents)

def prepare(work,semantics_only=False):
    tree=work/'tree';tree.mkdir()
    cases=selected_cases(semantics_only)
    if not semantics_only:cases=cases+[('shared','shared')]
    for name,mode in cases:
        size=8*4096 if mode=='semantics' else 64<<20
        with (tree/name).open('wb') as out:
            for _ in range(size//4096):out.write(b'Q'*4096)
    raw=work/'base.ext4'
    with raw.open('wb') as out:out.truncate(1<<30)
    run('mkfs.ext4','-q','-F','-b','4096','-E','lazy_itable_init=0,lazy_journal_init=0','-d',tree,raw)
    packed=work/'packed';run(ROOT/'target/release/comparison-overlaybd-fixture','pack',raw,packed)
    (packed/'base.data').chmod(0o444)
    return raw,packed

def one(work,output,raw,packed,system,pair,args):
    work.mkdir();backend=guest=None
    try:
        native=system=='native'
        backend=Native(work/'active',packed) if native else OverlayBD(work,raw,packed=packed,binary=args.baseline,cpu_affinity=[10,12])
        guest=Guest(work/'vm',backend.device,profile=args.profile,script=guest_script(args),shared_device=native)
        rows=[]
        if native and args.semantics_only:
            ordinary=guest.call('hold-before-install',file='semantics')
            installed=install(backend,guest,'semantics')
            assert installed['shared_pages']==8 and installed['private_pages']==0,installed
            converted=guest.call('check-after-install',file='semantics')
            save(output/f'pair-{pair}-{system}-existing-vma.json',dict(before=ordinary,installed=installed,after=converted))
            installed=install(backend,guest,'semantics')
            assert installed['shared_pages']==8 and installed['private_pages']==0,installed
            reclaimed=guest.call('inode-reclaim',file='semantics')
            save(output/f'pair-{pair}-{system}-inode-reclaim.json',reclaimed)
        for name,mode in selected_cases(args.semantics_only):
            if native:
                installed=install(backend,guest,name)
                assert installed['shared_pages']==(8 if mode=='semantics' else 16384) and installed['private_pages']==0, installed
            before=backend.call('metrics') if native and args.diagnostic else None
            row=probe(guest,name,mode,native,args.diagnostic)
            if before is not None:
                after=backend.call('metrics')
                row['backend_case_delta']={key:after[key]-value for key,value in before.items()}
            row.update(pair=pair,system=system,mode=mode,mount_options=args.mount_options)
            rows.append(row)
            save(output/f'pair-{pair}-{system}-{mode}.json',row)
            print(f'pair {pair} {system} {mode} complete',flush=True)
        stopped=guest.call('stop');guest.vm.wait('CMP_GUEST_PASS')
        check_kernel(guest)
        save(output/f'pair-{pair}-{system}-validation.json',dict(stopped=stopped,kernel_diagnostics=[],mount=guest.ready))
        return rows
    finally:
        close_runtime(work,output,f'pair-{pair}-{system}',[guest] if guest else [],[backend] if backend else [])

def sharing(work,output,packed,args):
    work.mkdir();backends=[];guests=[]
    try:
        for index in range(2):
            backend=Native(work/f'active{index}',packed);backends.append(backend)
            guest=Guest(work/f'vm{index}',backend.device,profile=args.profile,script=guest_script(args),shared_device=True);guests.append(guest)
            install(backend,guest,'shared')
        before=[g.call('hold',file='shared') for g in guests]
        request=work/'observer.json'
        save(request,dict(processes=[dict(pid=g.vm.process.pid,role='qemu') for g in guests],
            backing=[str(packed/'base.data')],compare_source_offsets=True))
        observation=json.loads(run('sudo','-n','python3',ROOT/'performance/scripts/memory.py',request,capture_output=True,text=True).stdout)
        assert observation['qemu_shared_backing_bytes'] >= 64<<20, observation
        assert observation['source_offset_comparison']==dict(common_bytes=64<<20,equal_pfn_bytes=64<<20,different_pfn_bytes=0),observation
        save(output/'sharing-pfns.json',observation)
        changed=guests[0].call('change',file='shared')
        unchanged=guests[1].call('unchanged',file='shared')
        assert changed==dict(shared_pages=16382,private_pages=2),changed
        assert unchanged['shared_pages']==16384 and unchanged['private_pages']==0,unchanged
        save(output/'sharing.json',dict(before=before,changed=changed,peer=unchanged))
        stopped=[]
        for guest in guests:
            stopped.append(guest.call('stop'));guest.vm.wait('CMP_GUEST_PASS');check_kernel(guest)
        save(output/'sharing-retired.json',stopped)
    finally:
        close_runtime(work,output,'sharing',guests,backends)

def comparison(rows):
    result=[]
    for mode in ['plain','mmap','store']:
        item=dict(mode=mode,required_for_g2=mode in ('plain','mmap'),
            role='required' if mode in ('plain','mmap') else 'diagnostic',metrics={})
        for metric in ['first_revisit_ns','repeat_ns']:
            values=[]
            for pair in sorted({r['pair'] for r in rows}):
                a=next(r for r in rows if (r['pair'],r['system'],r['mode'])==(pair,'native',mode))
                b=next(r for r in rows if (r['pair'],r['system'],r['mode'])==(pair,'overlaybd',mode))
                values.append(a[metric]/b[metric])
            item['metrics'][metric]=dict(ratios=values,median=statistics.median(values),minimum=min(values),maximum=max(values),limit=1.05,passed=statistics.median(values)<=1.05)
        result.append(item)
    return result

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--output',type=Path,required=True);p.add_argument('--baseline',type=Path,required=True)
    p.add_argument('--rounds',type=int,choices=[1,3,5],default=3);p.add_argument('--profile',choices=['basic','kasan'],default='basic')
    p.add_argument('--diagnostic',action='store_true')
    p.add_argument('--mount-options',default='noatime',help='ext4 mount options, e.g. noatime,nodelalloc or noatime,data=journal,nodelalloc')
    p.add_argument('--semantics-only',action='store_true',help='one 8-page semantics sequence per selected backend in a fresh VM; skip performance and sharing')
    p.add_argument('--native-only',action='store_true');p.add_argument('--skip-sharing',action='store_true');args=p.parse_args()
    if not args.mount_options:p.error('--mount-options must not be empty')
    rounds=1 if args.semantics_only else args.rounds
    args.output=args.output.resolve();args.output.mkdir(parents=True,exist_ok=False)
    ksm=Path('/sys/kernel/mm/ksm/run').read_text().strip()
    work=Path(tempfile.mkdtemp(prefix='native-e2-',dir=ROOT/'runtime'));rows=[]
    try:
        save(args.output/'config.json',dict(label='native-p2-e2',kernel=args.profile,vcpus=4,ram_mib=3072,filesystem_mib=1024,
            working_set_mib=8*4096/(1<<20) if args.semantics_only else 64,semantics_pages=8,semantics_only=args.semantics_only,
            mount_options=args.mount_options,cases=[mode for _,mode in selected_cases(args.semantics_only)],
            vcpu_host_cpus=[2,4,6,8],backend_host_cpus=[10,12],qemu_emulator_host_cpus=[14,16],guest_probe_cpu=0,ksm=False,buffer_mib=4,queues=1,
            completion='complete 8-page cache semantics sequence' if args.semantics_only else 'first full 4 KiB overwrite plus complete revisit; final fsync separately timed',
            rounds=rounds,native_only=args.native_only,sharing=not (args.skip_sharing or args.semantics_only),
            content_comparison='full byte comparison outside timing',layer_digest=False,diagnostic=args.diagnostic))
        run('sudo','-n','tee','/sys/kernel/mm/ksm/run',input='0\n',text=True,stdout=subprocess.DEVNULL)
        raw,packed=prepare(work,args.semantics_only)
        total=rounds;pair=1
        while pair<=total:
            order=['native'] if args.native_only else (['native','overlaybd'] if pair%2 else ['overlaybd','native'])
            for system in order:rows.extend(one(work/f'{pair}-{system}',args.output,raw,packed,system,pair,args))
            if not args.native_only and not args.semantics_only:
                cmp=comparison(rows);save(args.output/'comparison.json',cmp)
                if pair==3 and total==3 and any(v>m['limit'] for r in cmp if r['required_for_g2'] for m in r['metrics'].values() for v in m['ratios']):total=5
            pair+=1
        if not args.skip_sharing and not args.semantics_only:sharing(work/'sharing',args.output,packed,args)
    except BaseException as error:
        save(args.output/'error.json',dict(type=type(error).__name__,error=str(error)))
        raise
    finally:
        failed=sys.exc_info()[0] is not None
        errors=[]
        fields=['pair','system','mode','mount_options','first_ns','revisit_ns','first_revisit_ns','repeat_ns','fsync_ns','minor_faults','major_faults']
        def samples():
            with (args.output/'samples.csv').open('w') as stream:
                writer=csv.DictWriter(stream,fieldnames=fields,extrasaction='ignore',lineterminator='\n');writer.writeheader();writer.writerows(rows)
        cleanup_step(errors,'write samples',samples)
        cleanup_step(errors,'remove runtime',lambda:run('sudo','-n','rm','-rf','--',work))
        cleanup_step(errors,'restore KSM',lambda:run('sudo','-n','tee','/sys/kernel/mm/ksm/run',input=ksm+'\n',text=True,stdout=subprocess.DEVNULL))
        save(args.output/'cleanup.json',dict(runtime_removed=not work.exists(),
            ksm_restored=ksm if not any(e['stage']=='restore KSM' for e in errors) else None,errors=errors))
        if errors and not failed:raise RuntimeError(dict(cleanup_errors=errors))

if __name__=='__main__':main()
