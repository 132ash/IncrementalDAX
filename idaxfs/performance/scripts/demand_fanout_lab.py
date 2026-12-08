#!/usr/bin/env python3
"""Run mapping tests inside an owned host VM with file THP and KVM patches."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from native_e1 import ROOT,run,save,vm_module
from control_channel import host_channel
from implementation_paths import arguments, assignments, forward


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    arguments(parser)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--stage',nargs='+',choices=['smoke','access','sparse','branch','app','app-branch','profile','train','rollout','startup-read','startup-lifecycle','checkpoint-faults','write-regression','trajectory-a','trajectory-b','trajectory-large','agent-replay','lightweight-k1','lightweight-k2-c1','lightweight-k2-s1','lightweight-k2-c7','lightweight-k2-s7','lightweight-k3'],default=['smoke'])
    parser.add_argument('--io-trace', action='store_true')
    parser.add_argument('--cache-pages', action='store_true')
    parser.add_argument('--rollout-count', type=int, choices=[4,7], default=7)
    parser.add_argument('--agent-task',choices=['xarray-6992','sphinx-7590','prettier-6604'],default='xarray-6992')
    parser.add_argument('--agent-mode',choices=['single','early','grpo','bpo','tvcache','tvcache-parallel'],default='single')
    parser.add_argument('--fixture-disk',type=Path)
    parser.add_argument('--fixture-layout',choices=['application','checkpoint'],default='application')
    parser.add_argument('--export-fixture',action='store_true')
    parser.add_argument('--profile',default='basic')
    parser.add_argument('--host-kernel',type=Path,
                        default=ROOT/'build/kernel-native-host/arch/x86/boot/bzImage')
    parser.add_argument('--reporting-order',type=int,default=9)
    parser.add_argument('--rounds',type=int,default=3)
    parser.add_argument('--round-offset',type=int,default=0)
    parser.add_argument('--offline-catalog',type=Path)
    parser.add_argument('--systems',nargs='+',default=['native','overlaybd'])
    parser.add_argument('--package-systems',nargs='+',help='copy the same comparison implementations into each isolated L1')
    parser.add_argument('--detail-cache',action='store_true')
    parser.add_argument('--reclaim',choices=['off','stage','budget','inference'],default='off')
    parser.add_argument('--min-native-bytes',type=int,default=65536)
    parser.add_argument('--compact',choices=['on','off'],default='on')
    parser.add_argument('--stagger-ms',type=int,default=0)
    parser.add_argument('--source-policy',choices=['full','adaptive'],default='full')
    parser.add_argument('--dense-hint-bytes',type=int,default=262144)
    parser.add_argument('--hint-cache',choices=['on','off'],default='on')
    parser.add_argument('--descriptors',choices=['full','trained','demand'],default='trained')
    parser.add_argument('--startup-profile',choices=['timing','cpu'])
    parser.add_argument('--catalog-format',choices=['legacy','prepared-json','prepared-binary'],default='prepared-json')
    parser.add_argument('--omit-empty',action='store_true')
    parser.add_argument('--source-bindings',choices=['windows','envelope'],default='windows')
    parser.add_argument('--checkpoint-diagnostic',action='store_true')
    parser.add_argument('--prefault-group-check',action='store_true')
    parser.add_argument('--tool-diagnostic',action='store_true')
    parser.add_argument('--cpu-profile',action='store_true',help='separate guest/host perf diagnostic')
    parser.add_argument('--cpu-counters',action='store_true',help='also collect hardware counters; adds nested PMU overhead')
    parser.add_argument('--read-reuse-probe',action='store_true')
    parser.add_argument('--prepare-mode',choices=['off','record','sync','idle','runtime','combined'],default='off')
    parser.add_argument('--idle-seconds',type=float,default=0)
    parser.add_argument('--early-arrival-ms',type=float)
    parser.add_argument('--no-final-fanout',action='store_true')
    parser.add_argument('--readonly-tools',action='store_true')
    parser.add_argument('--suffix-pressure',choices=['normal','io'],default='normal')
    parser.add_argument('--preparation-suite',action='store_true')
    parser.add_argument('--fanout-pipeline',choices=['auto','legacy'],default='auto')
    parser.add_argument('--ram-writeback',choices=['on','off'],default='on')
    parser.add_argument('--catalog-retirement',choices=['auto','query'],default='auto')
    parser.add_argument('--catalog-restore',choices=['independent','reuse'],default='independent')
    args=parser.parse_args()
    if args.cpu_counters and not args.cpu_profile:
        parser.error('--cpu-counters requires --cpu-profile')
    if (args.cpu_profile or args.read_reuse_probe) and ('agent-replay' not in args.stage or args.agent_mode!='grpo'):
        parser.error('CPU/read diagnostics require agent-replay with GRPO')
    if args.read_reuse_probe and args.agent_task=='prettier-6604':
        parser.error('read reuse probe supports the Sphinx and Xarray Python fixtures')
    output=args.output.resolve()
    output.mkdir(parents=True,exist_ok=False)
    work=Path(tempfile.mkdtemp(prefix='native-lab-',dir=ROOT/'runtime'))
    vm=channel=None
    try:
        package=work/'package'
        (package/'bin').mkdir(parents=True)
        (package/'lib').mkdir()
        implementations=[]
        for name,path in assignments(args.implementation).items():
            if not (ROOT/path/'inventory.json').is_file():
                raise ValueError('missing frozen implementation inventory: '+path)
            implementations.append(path)
        save(package/'implementations.json',sorted(set(implementations)))
        if args.cpu_profile or args.checkpoint_diagnostic:
            shutil.copytree(ROOT/'build/round2-perf',package/'perf')
        shutil.copytree('/usr/share/seabios',package/'seabios')
        shutil.copytree('/usr/share/qemu',package/'qemu')
        if args.offline_catalog:
            (package/'offline').mkdir()
            for path in [args.offline_catalog/'base-manifest.json',*args.offline_catalog.glob('*.prepared')]:
                shutil.copy2(path,package/'offline'/path.name)
        binaries=[Path('/usr/bin/qemu-img'),Path('/usr/bin/cpio'),ROOT/'build/qemu/qemu-system-x86_64',
            ROOT/'target/release/idax-overlaybd',ROOT/'build/agentenv-durable-target/release/uvm-ublk-daemon']
        for binary in binaries:
            if binary.name in ('qemu-img','cpio'): shutil.copy2(binary,package/'bin'/binary.name)
            libraries=run('ldd',binary,capture_output=True,text=True).stdout
            for path in re.findall(r'(?:=>\s+|^\s*)(/\S+)',libraries,re.M):
                source=Path(path)
                if source.is_file(): shutil.copyfile(source,package/'lib'/source.name)
        (package/'governor').write_text(Path('/sys/devices/system/cpu/cpu2/cpufreq/scaling_governor').read_text())
        disk=work/'scratch.ext4'
        with disk.open('wb') as stream: stream.truncate(24<<30)
        run('mkfs.ext4','-q','-F','-E','lazy_itable_init=0,lazy_journal_init=0',disk)
        init=(ROOT/'benchmarks/guest/guest_init.sh').read_text().replace('benchmarks/guest/guest.py',
            'performance/scripts/native_mapping_lab_guest.py')
        import shlex
        init=init.replace('#!/bin/bash', '#!/bin/bash\nexport IDAX_LAB_PACKAGE=' +
            shlex.quote('/host/'+str(package.relative_to(ROOT))), 1)
        (work/'init.sh').write_text(init)
        vm=vm_module.VM.__new__(vm_module.VM)
        vm.__init__(work,'basic',vm_module.initrd(work,'CMP',str((work/'init.sh').relative_to(ROOT))),
            suite='CMP',drives=[disk,*([args.fixture_disk.resolve()] if args.fixture_disk else [])],idax_device=False,drive_cache='none',
            kernel_path=args.host_kernel.resolve(),
            kernel_append='rcupdate.rcu_expedited=1',extra_args=[
                '-m','24576','-smp','24','-machine','mem-merge=off',
                '-fsdev',f'local,id=out,path={output},security_model=none',
                '-device','virtio-9p-pci,fsdev=out,mount_tag=out',
                '-device','virtio-serial-pci','-chardev',f'socket,id=bench,path={work}/control.sock,server=on,wait=off',
                '-device','virtserialport,chardev=bench,name=idax-bench'])
        for cpu in vm.qmp.execute('query-cpus-fast'):
            os.sched_setaffinity(cpu['thread-id'],{cpu['cpu-index']*2})
        channel=host_channel(work)
        vm.qmp.execute('cont')
        ready=channel.receive('READY')
        save(output/'lab.json',dict(ready=ready,outer_kernel=os.uname().release,ram_mib=24576,
            vcpu_host_cpus=list(range(0,48,2)),file_thp=True,rounds=args.rounds,profile=args.profile,reporting_order=args.reporting_order,
            host_kernel=dict(path=str(args.host_kernel.resolve()),bytes=args.host_kernel.stat().st_size,
                             mtime_ns=args.host_kernel.stat().st_mtime_ns),
            cpu=next(line.split(':',1)[1].strip() for line in Path('/proc/cpuinfo').read_text().splitlines()
                if line.startswith('model name')),host_memory=Path('/proc/meminfo').read_text(),
            filesystem=run('df','-T',ROOT,capture_output=True,text=True).stdout,
            stages=args.stage,systems=args.systems,package_systems=args.package_systems or args.systems,round_offset=args.round_offset,
            implementation=args.implementation,system_min_native_bytes=args.system_min_native_bytes,
            offline_catalog=str(args.offline_catalog) if args.offline_catalog else None,
            fixture_layout=args.fixture_layout,fixture_disk=str(args.fixture_disk) if args.fixture_disk else None))
        if args.fixture_disk:
            channel.send('COMMAND',dict(operation='stage-fixtures',tasks=[args.agent_task],reuse=True,layout=args.fixture_layout))
            channel.receive('RESULT')
        jobs=[('',stage,[]) for stage in args.stage]
        if args.preparation_suite:
            jobs=[
                ('io-pressure','trajectory-large',['--systems','prep-off','prep-runtime','prep-combined','--suffix-pressure','io']),
                ('cpu-stagger','trajectory-a',['--systems','prep-off','prep-runtime','prep-combined','--stagger-ms','250']),
                ('no-final','trajectory-a',['--systems','prep-off','prep-record','prep-runtime','prep-combined','--no-final-fanout']),
                ('readonly','trajectory-b',['--systems','prep-off','prep-record','prep-sync','prep-idle','prep-runtime','prep-combined','--readonly-tools','--no-final-fanout']),
                ('idle1','trajectory-a',['--systems','prep-off','prep-idle','prep-combined','--idle-seconds','1','--no-final-fanout']),
                ('idle5','trajectory-a',['--systems','prep-off','prep-idle','prep-combined','--idle-seconds','5','--no-final-fanout']),
                ('early-arrival','trajectory-a',['--systems','prep-off','prep-idle','prep-combined','--idle-seconds','5','--early-arrival-ms','1','--no-final-fanout'])]
        for job,stage,options in jobs:
            label=(job+'-' if job else '')+stage
            stage_output='/out/'+(job+'/' if job else '')+stage
            command=['python3','performance/scripts/demand_fanout.py','--stage',stage,'--rounds',str(args.rounds),
                '--profile',args.profile,'--reporting-order',str(args.reporting_order),'--output',stage_output,
                '--min-native-bytes',str(args.min_native_bytes),'--compact',args.compact,'--stagger-ms',str(args.stagger_ms),'--source-policy',args.source_policy,'--dense-hint-bytes',str(args.dense_hint_bytes),'--hint-cache',args.hint_cache,'--descriptors',args.descriptors,'--reclaim',args.reclaim,'--systems',*args.systems]+(['--detail-cache'] if args.detail_cache else [])
            command.extend(['--catalog-format',args.catalog_format,'--source-bindings',args.source_bindings])
            if args.omit_empty:command.append('--omit-empty')
            if args.checkpoint_diagnostic:command.append('--checkpoint-diagnostic')
            if args.prefault_group_check:command.append('--prefault-group-check')
            if args.tool_diagnostic:command.append('--tool-diagnostic')
            if args.cpu_profile:command.append('--cpu-profile')
            if args.cpu_counters:command.append('--cpu-counters')
            if args.read_reuse_probe:command.append('--read-reuse-probe')
            command.extend(['--prepare-mode',args.prepare_mode,'--idle-seconds',str(args.idle_seconds)])
            command.extend(['--stagger-ms',str(args.stagger_ms),'--suffix-pressure',args.suffix_pressure])
            command.extend(['--fanout-pipeline',args.fanout_pipeline])
            command.extend(['--ram-writeback',args.ram_writeback])
            command.extend(['--catalog-retirement',args.catalog_retirement])
            command.extend(['--catalog-restore',args.catalog_restore])
            command.extend(forward(args))
            command.extend(['--agent-task',args.agent_task,'--agent-mode',args.agent_mode])
            command.extend(['--rollout-count',str(args.rollout_count)])
            if args.io_trace:command.append('--io-trace')
            if args.cache_pages:command.append('--cache-pages')
            command.extend(['--round-offset',str(args.round_offset)])
            if args.export_fixture:command.append('--export-fixture')
            if args.fixture_disk and args.fixture_layout=='checkpoint':
                fixture_stage='trajectory-b' if stage=='trajectory-large' else stage
                command.extend(['--input-fixture',str(Path(ready['root'])/'build/checkpoint-fixtures'/fixture_stage)])
            if args.offline_catalog:command.extend(['--offline-catalog',str(Path(ready['root'])/'build/checkpoint-offline')])
            if args.early_arrival_ms is not None:command.extend(['--early-arrival-ms',str(args.early_arrival_ms)])
            if args.no_final_fanout:command.append('--no-final-fanout')
            if args.readonly_tools:command.append('--readonly-tools')
            if args.startup_profile:command.extend(['--startup-profile',args.startup_profile])
            command.extend(options)
            channel.send('COMMAND',dict(operation='run',command=command,log=label+'.log'))
            result=channel.receive('RESULT')
            save(output/(label+'-exit.json'),result)
            if result['returncode']: raise RuntimeError(result)
            print(label+' lab complete',flush=True)
        channel.send('COMMAND',dict(operation='stop'))
        channel.receive('RESULT')
        vm.wait('CMP_GUEST_PASS')
        failures=re.findall(r'^.*(?:BUG:|WARNING:|KASAN:|possible circular locking|kernel panic|Kernel panic|Oops:).*$' ,
                            vm.log.read_text(errors='replace'),re.M)
        save(output/'host-kernel-check.json',dict(diagnostics=failures))
        if failures:raise RuntimeError(dict(host_kernel_diagnostics=failures))
    finally:
        if channel: channel.close()
        if vm:
            if hasattr(vm,'process'):vm.close()
            if hasattr(vm,'log') and vm.log.exists():shutil.copyfile(vm.log,output/'host-vm.log')
        run('sudo','-n','rm','-rf','--',work)
        save(output/'lab-cleanup.json',dict(runtime_removed=not work.exists()))


if __name__=='__main__': main()
