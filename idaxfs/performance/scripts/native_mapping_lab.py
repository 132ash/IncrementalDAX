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


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--stage',nargs='+',choices=['e1','e2','e3','e4'],default=['e1','e2','e3','e4'])
    parser.add_argument('--rounds',type=int,default=3)
    parser.add_argument('--modes',nargs='+',default=['n0','n1'])
    parser.add_argument('--file-thp',action='store_true')
    parser.add_argument('--trace',action='store_true')
    args=parser.parse_args()
    output=args.output.resolve()
    output.mkdir(parents=True,exist_ok=False)
    work=Path(tempfile.mkdtemp(prefix='native-lab-',dir=ROOT/'runtime'))
    vm=channel=None
    try:
        package=work/'package'
        (package/'bin').mkdir(parents=True)
        (package/'lib').mkdir()
        shutil.copytree('/usr/share/seabios',package/'seabios')
        shutil.copytree('/usr/share/qemu',package/'qemu')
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
        (work/'init.sh').write_text(init)
        vm=vm_module.VM(work,'basic',vm_module.initrd(work,'CMP',str((work/'init.sh').relative_to(ROOT))),
            suite='CMP',drives=[disk],idax_device=False,drive_cache='none',
            kernel_path=ROOT/'build/kernel-native-host/arch/x86/boot/bzImage',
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
            vcpu_host_cpus=list(range(0,48,2)),file_thp=args.file_thp,rounds=args.rounds,modes=args.modes,
            cpu=next(line.split(':',1)[1].strip() for line in Path('/proc/cpuinfo').read_text().splitlines()
                if line.startswith('model name')),host_memory=Path('/proc/meminfo').read_text(),
            filesystem=run('df','-T',ROOT,capture_output=True,text=True).stdout))
        for stage in args.stage:
            command=['python3','performance/scripts/native_mapping.py','--stage',stage,'--rounds',str(args.rounds),
                '--output','/out/'+stage,'--modes',*args.modes]
            if args.file_thp: command.append('--file-thp')
            if args.trace: command.append('--trace')
            channel.send('COMMAND',dict(operation='run',command=command,log=stage+'.log'))
            result=channel.receive('RESULT')
            save(output/(stage+'-exit.json'),result)
            if result['returncode']: raise RuntimeError(result)
            print(stage+' lab complete',flush=True)
        channel.send('COMMAND',dict(operation='stop'))
        channel.receive('RESULT')
        vm.wait('CMP_GUEST_PASS')
    finally:
        if channel: channel.close()
        if vm:
            vm.close()
            shutil.copyfile(vm.log,output/'host-vm.log')
        run('sudo','-n','rm','-rf','--',work)
        save(output/'lab-cleanup.json',dict(runtime_removed=not work.exists()))


if __name__=='__main__': main()
