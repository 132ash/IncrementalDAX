#!/usr/bin/env python3
"""Two alternating rounds of the frozen Xarray agent's BPO branch graph."""
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tarfile
import time
import urllib.request

from p0 import ROOT,CREDS,ENV
from lifecycle import http,processes,runtime_process,cleanup_wait,native_server_fds
sys.path.insert(0,str(ROOT/'scripts'))
from observe import measure,backing_files
from control import command

HOME_ROOT=ROOT/'runtime/aenv'
WORK=HOME_ROOT/'firecracker-work'
IMAGE='localhost:15000/idax/xarray-6992:fixture'
TRACE=ROOT/'build/workload/trace'


def cli(*args):
    process=subprocess.run([str(ROOT/'build/integrated/cargo/release/aenv'),*args],env=ENV,
        capture_output=True,text=True,timeout=1800)
    if process.returncode:raise RuntimeError(process.stderr.strip())
    return process.stdout.strip()


def locate(sid):
    for pid in processes():
        try:
            if '/'+sid+'/' in os.readlink(f'/proc/{pid}/fd/1'):
                directory=Path(f'/proc/{pid}/cwd').resolve()
                if (directory/'firecracker.socket').is_socket():return dict(sid=sid,pid=pid,work=directory)
        except OSError:pass
    raise RuntimeError('Firecracker process not found for '+sid)


def start():
    sid=cli('start','--cold','-d','--timeout','7200','--cpu','2','--memory','2048',IMAGE)
    return locate(sid)


def start_service(mode,output,cgroup):
    subprocess.run([sys.executable,str(ROOT/'scripts/configure.py'),'--mode',mode],check=True,stdout=subprocess.DEVNULL)
    log=(output/'server.log').open('wb')
    def enter(): (cgroup/'cgroup.procs').write_text(str(os.getpid()))
    server=subprocess.Popen([str(ROOT/'build/integrated/cargo/release/server'),'--config',str(ROOT/f'runtime/{mode}.toml')],
        stdout=log,stderr=subprocess.STDOUT,preexec_fn=enter)
    deadline=time.monotonic()+45
    while True:
        if server.poll() is not None:raise RuntimeError('service startup failed; see '+str(output/'server.log'))
        try:http('/sandboxes');break
        except Exception:
            if time.monotonic()>deadline:raise
            time.sleep(.1)
    return server,log


def stop_service(server,log,cgroup):
    server.terminate()
    try:server.wait(timeout=15)
    except subprocess.TimeoutExpired:server.kill();server.wait()
    log.close()
    deadline=time.monotonic()+10
    while (cgroup/'cgroup.procs').read_text().strip() and time.monotonic()<deadline:time.sleep(.1)
    assert not (cgroup/'cgroup.procs').read_text().strip(),'service left cgroup processes'


def install_trace(instance):
    bundle=ROOT/'build/workload/replay.tar'
    if not bundle.exists():
        with tarfile.open(bundle,'w') as archive:
            archive.add(TRACE,arcname='idax-trace')
            archive.add(ROOT/'src/measure/agent_replay.py',arcname='idax-replay.py')
            archive.add(ROOT/'build/workload/agent_cache.py',arcname='agent_cache.py')
    cli('upload',instance['sid'],str(bundle),'/run/replay.tar')
    cli('exec',instance['sid'],'--','bash','-c','tar -C /run -xf /run/replay.tar; rm /run/replay.tar')
    assert cli('exec',instance['sid'],'--','git','-C','/testbed','rev-parse','HEAD')=='45c0a114e2b7b27b83c9618bc05b36afac82183c'


def segment(instance,name,branch):
    result=json.loads(cli('exec',instance['sid'],'--','/usr/bin/python3','/run/idax-replay.py',name,branch))
    print(json.dumps({'branch':branch,'segment':name,'wall_ns':result['wall_ns']}),flush=True)
    return result


def configs():
    found=[]
    for pattern in ('**/image.json','**/mem_image.json'):
        for path in WORK.glob(pattern):
            try:
                value=json.loads(path.read_text())
                if isinstance(value.get('lowers'),list):found.append(path)
            except (OSError,ValueError):pass
    return sorted(set(found))


def observe(instances,cgroup,output,label):
    for row in instances:
        row['cache']=json.loads(cli('exec',row['sid'],'--','/usr/bin/python3','-c',
            'import sys,json;sys.path.insert(0,"/run");from agent_cache import census;print(json.dumps(census()))'))
    sample=measure(instances,cgroup,configs());sample['stage']=label
    (output/(label+'-memory.json')).write_text(json.dumps(sample,indent=2)+'\n')
    return sample


def collect(instance,output,branch):
    destination=output/branch;destination.mkdir()
    cli('exec',instance['sid'],'--','bash','-c',f'tar -C /run/idax-results -cf /run/results.tar {branch}; git -C /testbed diff --binary >/run/final.diff')
    cli('download',instance['sid'],'/run/results.tar',str(destination/'results.tar'))
    cli('download',instance['sid'],'/run/final.diff',str(destination/'patch.diff'))


def capture_timings():
    result=[]
    for path in WORK.glob('managed-snapshots/**/capture-timing.json'):
        value=json.loads(path.read_text());value['path']=str(path);result.append(value)
    return result


def run_once(mode,round_number,output):
    cgroup=Path('/sys/fs/cgroup')/f'idax-m1-{mode}-{round_number}';cgroup.mkdir()
    server,log=start_service(mode,output,cgroup)
    before=processes();devices=set(Path('/dev').glob('ublkb*'));fds=native_server_fds()
    owned=[];record=dict(mode=mode,round=round_number,actions=[],observations=[],fork_ns=[],fork_intervals=[],passed=False)
    if mode=='idax':
        record['vsock_reconnect']=os.environ.get('IDAX_VSOCK_RECONNECT','fast')
        record['restore_prefault_budget_bytes']=int(os.environ.get('IDAX_RESTORE_PREFAULT_BYTES',str(128<<10)))
    try:
        started=time.monotonic_ns();parent=start();owned.append(parent)
        record['start_ns']=time.monotonic_ns()-started;install_trace(parent)
        for name in ('read_repo','trace_index_state'):record['actions'].append(segment(parent,name,'backbone'))
        record['observations'].append(observe([parent],cgroup,output,'prefix'))
        for generation in ('early','late'):
            if generation=='late':
                started=time.monotonic_ns();snapshot=cli('snapshot','create',parent['sid']).splitlines()[0].split()[-1]
                record['snapshot_ns']=time.monotonic_ns()-started;record['snapshot']=snapshot
            started=time.monotonic_ns();response=http('/sandboxes/'+parent['sid']+'/fork',{'count':3})
            ended=time.monotonic_ns()
            record['fork_ns'].append(ended-started)
            children=[locate(r['sandbox']['sandboxID']) for r in response if r.get('sandbox')]
            owned.extend(children);assert len(children)==3,response
            record['fork_intervals'].append(dict(generation=generation,start_ns=started,end_ns=ended,
                parent_work=str(parent['work']),children=[str(c['work']) for c in children]))
            active=[parent,*children]
            record['observations'].append(observe(active,cgroup,output,generation+'-fork-ready'))
            def branch_run(index):
                if index==0:
                    names=('core_patch','core_verify') if generation=='early' else ('backbone_finish',)
                    branch='backbone'
                else:
                    branch=f'{generation}_{index}';names=(branch+'_inspect',branch+'_finish')
                return [segment(active[index],name,branch) for name in names]
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futures=[pool.submit(branch_run,i) for i in range(4)]
                for future in futures:record['actions'].extend(future.result())
            record['observations'].append(observe(active,cgroup,output,generation+'-tasks-complete'))
            # Downloads occur after all memory/capture observations for these
            # retiring branches: sendfile can materialize/pin file-cache pages.
            for index,child in enumerate(children,1):
                collect(child,output,f'{generation}_{index}')
                cli('delete',child['sid']);owned.remove(child)
        collect(parent,output,'backbone')
        record['capture_timings']=capture_timings()
        record['tool_wall_seconds']=sum(r['wall_ns'] for r in record['actions'])/1e9
        record['tool_cpu_seconds']=sum(r['cpu_seconds'] for r in record['actions'])
        record['cgroup_memory_peak_bytes']=int((cgroup/'memory.peak').read_text())
        record['physical_union_bytes']=max(r['physical_union_bytes'] for r in record['observations'])
        record['file_cache_union_bytes']=max(r['file_cache_union_bytes'] for r in record['observations'])
        record['passed']=True
    except Exception as error:
        record['error']=str(error);raise
    finally:
        for instance in owned:
            try:cli('delete',instance['sid'])
            except Exception as error:record.setdefault('cleanup_errors',[]).append(str(error))
        record['cleanup']=cleanup_wait(before,devices)
        record['cleanup']['new_native_server_fds']=[r for r in native_server_fds() if r not in fds]
        if any(record['cleanup'].values()) or record.get('cleanup_errors'):record['passed']=False
        stop_service(server,log,cgroup);cgroup.rmdir()
        (output/'result.json').write_text(json.dumps(record,indent=2)+'\n')
    return record


def clear_owned_snapshots():
    for name in ('snapshot-store','snapshot-local-cache','firecracker-work/managed-snapshots'):
        path=HOME_ROOT/name
        if path.exists():shutil.rmtree(path)


def warm(mode,output):
    cgroup=Path('/sys/fs/cgroup')/('idax-m1-warm-'+mode);cgroup.mkdir()
    server,log=start_service(mode,output,cgroup)
    try:
        instance=start();cli('delete',instance['sid'])
    finally:stop_service(server,log,cgroup);cgroup.rmdir()


def main():
    assert os.geteuid()==0
    root=ROOT/'results/runs'/('p4-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()));root.mkdir(parents=True)
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    report=dict(phase='P4',passed=False,run=str(root.relative_to(ROOT)),task='pydata__xarray-6992',
        agent='existing deepseek-chat tool trajectory replay',concurrent_sandboxes=4,total_branch_paths=7,runs=[])
    try:
        for mode in ('overlaybd','idax'):
            path=root/('warm-'+mode);path.mkdir();warm(mode,path)
        # Both image formats already prepared; identical cold host cache before
        # each measured VM cold start. The base conversion is not charged to VM startup.
        for round_number,modes in [(1,('overlaybd','idax')),(2,('idax','overlaybd'))]:
            for mode in modes:
                clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
                path=root/f'r{round_number}-{mode}';path.mkdir()
                report['runs'].append(run_once(mode,round_number,path))
        branches=['backbone']+[f'{generation}_{n}' for generation in ('early','late') for n in range(1,4)]
        reference=root/'r1-overlaybd'
        for branch in branches:
            expected=(reference/branch/'patch.diff').read_bytes()
            assert expected,branch+' produced no repair patch'
            for round_number,mode in [(1,'idax'),(2,'idax'),(2,'overlaybd')]:
                assert (root/f'r{round_number}-{mode}'/branch/'patch.diff').read_bytes()==expected,(branch,mode,round_number)
        expected={(a['branch'],a['segment']):[s['exit_code'] for s in a['actions']] for a in report['runs'][0]['actions']}
        for run in report['runs'][1:]:
            actual={(a['branch'],a['segment']):[s['exit_code'] for s in a['actions']] for a in run['actions']}
            assert actual==expected,'task exit-code trajectory differs'
        report['all_branch_patches_byte_equal']=True;report['tool_exit_codes_equal']=True
        report['passed']=all(r['passed'] for r in report['runs'])
    except Exception as error:report['error']=str(error);raise
    finally:
        (root/'result.json').write_text(json.dumps(report,indent=2)+'\n')
        (ROOT/'results/p4.json').write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps({k:v for k,v in report.items() if k!='runs'},indent=2),flush=True)


if __name__=='__main__':main()
