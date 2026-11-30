"""Preserve the actually loaded source and binary metadata for each sample."""
import json
import importlib.util
import os
from pathlib import Path
import shutil
import sys


def capture(root,output,label,args):
    destination=output/(label+'-implementation');destination.mkdir()
    sources={}
    for name in ('native_catalog','native_memory','prepared_catalog','compact_catalog','native','qmp',
                 'native_e1','native_stages','control_channel','demand_fanout'):
        module=sys.modules.get(name)
        if module and getattr(module,'__file__',None):sources['controller-'+name+'.py']=Path(module.__file__)
        else:
            spec=importlib.util.find_spec(name)
            if spec and spec.origin:sources['controller-'+name+'.py']=Path(spec.origin)
    guest=Path(os.environ.get('IDAX_GUEST_SCRIPTS',root/'performance/scripts'))
    for name in ('native_checkpoint_guest','demand_catalog_guest','native_e2_guest','native_mapping_guest','sparse_agent_guest'):
        sources['guest-'+name+'.py']=guest/(name+'.py')
    for name in ('demand_fanout','demand_branch','checkpoint_trajectory','checkpoint_prepare_control',
                 'checkpoint_write','checkpoint_faults','memory_rollout','startup_read'):
        sources['common-'+name+'.py']=root/'performance/scripts'/(name+'.py')
    sources['common-checkpoint_workload_guest.py']=root/'benchmarks/support/checkpoint_workload_guest.py'
    control=Path(os.environ.get('IDAX_CONTROL_ROOT',root/'linux/qemu'))
    for name in ('checkpoint_prepare','migration_writeback'):
        source=control/(name+'.py')
        if source.exists():sources['controller-'+name+'.py']=source
    files=[]
    for name,source in sources.items():
        target=destination/name;shutil.copy2(source,target)
        assert source.read_bytes()==target.read_bytes()
        st=source.stat();files.append(dict(path=str(source),copy=str(target),bytes=st.st_size,mtime_ns=st.st_mtime_ns,byte_equal=True))
    binaries=[]
    for kind,path in [('kernel',getattr(args,'kernel_path',root/f'build/kernel-{args.profile}/arch/x86/boot/bzImage')),
                      ('qemu',getattr(args,'qemu_path',root/'build/qemu/qemu-system-x86_64')),
                      ('backend',getattr(args,'native_binary',root/'target/release/idax-overlaybd')),
                      ('overlaybd',args.baseline)]:
        st=Path(path).stat();binaries.append(dict(kind=kind,path=str(path),bytes=st.st_size,mtime_ns=st.st_mtime_ns))
    value=dict(command=list(sys.argv),cwd=str(Path.cwd()),controller_cpus=sorted(os.sched_getaffinity(0)),
        files=files,binaries=binaries,binary_placement='isolated host filesystem')
    (destination/'inventory.json').write_text(json.dumps(value,indent=2)+'\n')
    return str(destination/'inventory.json')
