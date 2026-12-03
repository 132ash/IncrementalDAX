"""Preserve the actually loaded source and binary metadata for each sample."""
import json
import importlib.util
import os
from pathlib import Path
import shutil
import sys


def capture(root,output,label,args):
    from implementation_paths import assignments
    selected=assignments(getattr(args,'implementation',[])).get(args.variant)
    if selected:
        expected=(root/selected).resolve()
        for name in ('native_catalog','native_memory','prepared_catalog','native','qmp'):
            module=sys.modules.get(name)
            spec=importlib.util.find_spec(name) if module is None else None
            origin=getattr(module,'__file__',None) if module is not None else getattr(spec,'origin',None)
            if not origin or not Path(origin).resolve().is_relative_to(expected/'linux/qemu'):
                raise ValueError('loaded controller differs from selected implementation: '+name)
        for name in ('catalog_wire','catalog_native','catalog_query'):
            if not (expected/'benchmarks/support'/(name+'.py')).is_file():continue
            module=sys.modules.get(name)
            origin=module.__file__ if module is not None else importlib.util.find_spec(name).origin
            if Path(origin).resolve()!=expected/'benchmarks/support'/(name+'.py'):
                raise ValueError('catalog support differs from selected implementation: '+name)
        if Path(os.environ['IDAX_GUEST_SCRIPTS']).resolve()!=expected/'performance/scripts':
            raise ValueError('guest differs from selected implementation')
        for key,relative in [('kernel_path',f'build/kernel-{args.profile}/arch/x86/boot/bzImage'),
                             ('qemu_path','build/qemu/qemu-system-x86_64'),
                             ('native_binary','target/release/idax-overlaybd')]:
            if Path(getattr(args,key)).resolve()!=expected/relative:
                raise ValueError('binary differs from selected implementation: '+key)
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
    checks=guest/'demand_catalog_checks_guest.py'
    if checks.is_file():sources['guest-demand_catalog_checks_guest.py']=checks
    for name in ('demand_fanout','demand_branch','checkpoint_trajectory','checkpoint_prepare_control',
                 'checkpoint_write','checkpoint_faults','memory_rollout','startup_read','startup_lifecycle','agent_replay','rl_rollout'):
        sources['common-'+name+'.py']=root/'performance/scripts'/(name+'.py')
    sources['common-checkpoint_workload_guest.py']=root/'benchmarks/support/checkpoint_workload_guest.py'
    for name in ('lightweight_guest','lightweight_small_guest','lightweight_diagnostics_guest','agent_io','agent_cache'):
        source=root/'benchmarks/support'/(name+'.py')
        if source.is_file():sources['common-'+name+'.py']=source
    for name in ('lightweight_k1','lightweight_k2','lightweight_k3','lightweight_fixture','block_io_probe','backend_startup_probe',
                 'lightweight_host_probe','startup_profile','agent_cache_observer','memory'):
        source=root/'performance/scripts'/(name+'.py')
        if source.is_file():sources['common-'+name+'.py']=source
    for name in ('catalog_wire','catalog_query','catalog_native'):
        source=(root/selected if selected else root)/'benchmarks/support'/(name+'.py')
        if source.exists():sources['support-'+name+'.py']=source
    for name in ('implementation_imports.py','implementation_bootstrap/sitecustomize.py'):
        sources['common-'+name.replace('/','-')]=root/'benchmarks/support'/name
    control=Path(os.environ.get('IDAX_CONTROL_ROOT',root/'linux/qemu'))
    for name in ('catalog-query.so','catalog-codec.so','catalog-runtime.so'):
        source=control.parents[1]/'build'/name
        if source.exists():sources['helper-'+name]=source
    for name in ('idax.c','idax.json'):
        if (control/name).exists():sources['qemu-'+name]=control/name
    for name in ('checkpoint_prepare','migration_writeback','prefault_group','native_block','native_block_gc'):
        source=control/(name+'.py')
        if source.exists():sources['controller-'+name+'.py']=source
    source=guest/'lightweight_k3_guest.py'
    if source.is_file():sources['guest-lightweight_k3_guest.py']=source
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
        files=files,binaries=binaries,binary_placement='isolated host filesystem',
        selected_implementation=selected,selected_paths_verified=bool(selected))
    (destination/'inventory.json').write_text(json.dumps(value,indent=2)+'\n')
    return str(destination/'inventory.json')
