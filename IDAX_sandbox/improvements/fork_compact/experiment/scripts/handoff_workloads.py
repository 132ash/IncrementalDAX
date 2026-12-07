"""Controlled size/density sweep alongside the frozen real repository replays."""
from phase1 import ROOT
from common import p4, save, snapshot_artifacts, select_task
from lifecycle import processes, cleanup_wait, native_server_fds
from pathlib import Path
import json
import os
import time

SPECS={
    'small': [4096]*4096,
    'large': [32<<20],
    'mixed': [4096]*512+[4<<20]*4,
    'overwrite': [64<<10]*512,
}


def program(spec,write,overwrite=False):
    return '''import json, pathlib
sizes=json.loads(%r)
root=pathlib.Path('/root/idax-density');root.mkdir(exist_ok=True)
for n,size in enumerate(sizes):
    path=root/str(n)
    expected=bytes([1+n%%251])*size
    if %r: path.write_bytes(expected)
    if %r and n%%2==0:
        expected=b'Z'*size
        if %r: path.write_bytes(expected)
    assert path.read_bytes()==expected,(n,size)
print(json.dumps(dict(files=len(sizes),bytes=sum(sizes),byte_equal=True)))
''' % (json.dumps(spec),write,overwrite,write)


select_task('xarray-6992')
root=ROOT/'results/runs'/('handoff-density-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()))
root.mkdir(parents=True)
Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
report=dict(phase='handoff density/size sweep',passed=False,run=str(root.relative_to(ROOT)),runs=[])
os.environ.update(IDAX_NATIVE_GC='off',IDAX_COMPACT_MODE='off',IDAX_NATIVE_QUEUES='1',
    IDAX_BUNDLE_BATCH_SYNC='off',IDAX_PRE_FREEZE_SYNC='off',IDAX_IMAGE_GC='off',
    IDAX_GUEST_REPLY_BATCH='on',IDAX_RETIRED_BINDINGS='off',IDAX_BINDING_DRAIN='off')
try:
    path=root/'warm';path.mkdir();p4.warm('idax',path)
    for n in (1,2):
        for name,spec in SPECS.items():
            for mode in (('off','on') if n==1 else ('on','off')):
                p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
                path=root/f'r{n}-{name}-{mode}';path.mkdir()
                os.environ.update(IDAX_HANDOFF_BATCH=mode,IDAX_FORK_TIMELINE=str(path/'timeline.jsonl'))
                cgroup=Path('/sys/fs/cgroup/idax-density');cgroup.mkdir()
                server,log=p4.start_service('idax',path,cgroup)
                before,devices,fds=processes(),set(Path('/dev').glob('ublkb*')),native_server_fds()
                owned=[];record=dict(round=n,workload=name,batch=mode,passed=False,
                    raw_directory=str(path.relative_to(ROOT)))
                try:
                    parent=p4.start();owned.append(parent)
                    record['payload']=json.loads(p4.cli('exec',parent['sid'],'--','python3','-c',program(spec,True,name=='overwrite')))
                    tick=time.monotonic_ns()
                    result=p4.http('/sandboxes/'+parent['sid']+'/fork',{'count':3})
                    record['fork_ns']=time.monotonic_ns()-tick
                    children=[p4.locate(r['sandbox']['sandboxID']) for r in result if r.get('sandbox')]
                    owned.extend(children);assert len(children)==3,result
                    record['captures']=snapshot_artifacts()
                    for vm in [parent,*children]:
                        check=json.loads(p4.cli('exec',vm['sid'],'--','python3','-c',program(spec,False,name=='overwrite')))
                        assert check==record['payload']
                    record['passed']=True
                finally:
                    for vm in owned:p4.cli('delete',vm['sid'])
                    record['cleanup']=cleanup_wait(before,devices)
                    record['cleanup']['new_native_server_fds']=[r for r in native_server_fds() if r not in fds]
                    assert not any(record['cleanup'].values()),record['cleanup']
                    p4.stop_service(server,log,cgroup);cgroup.rmdir()
                    record['cgroup_removed']=not cgroup.exists()
                    save(path/'result.json',record)
                report['runs'].append(record);save(root/'result.json',report)
                print(json.dumps(record),flush=True)
    report['passed']=all(r['passed'] for r in report['runs'])
finally:
    save(root/'result.json',report);save(ROOT/'results/p4.json',report)
