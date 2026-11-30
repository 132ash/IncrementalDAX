#!/usr/bin/env python3
"""Isolated KVM/THP host setup and command execution over virtio serial."""
import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import sys
sys.path.insert(0,'/host/benchmarks/support')
from control_channel import guest_channel


def run(*args, **kwargs):
    return subprocess.run(list(map(str,args)),check=True,**kwargs)


def main():
    channel=guest_channel()
    Path('/mnt/lab').mkdir(parents=True,exist_ok=True)
    Path('/out').mkdir(exist_ok=True)
    run('mount','/dev/vdb','/mnt/lab')
    run('mount','-t','9p','-o','trans=virtio,version=9p2000.L','out','/out')
    root=Path('/mnt/lab/project')
    root.mkdir()
    host=Path('/host')
    package=next(Path('/host/runtime').glob('native-lab-*/package'))
    for directory in ('performance/scripts','performance/fixtures','benchmarks/support','benchmarks/guest',
                      'tests/guest/shared','linux/qemu',*json.loads((package/'implementations.json').read_text())):
        if not (host/directory).exists():continue
        shutil.copytree(host/directory,root/directory,ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copyfile(host/'Cargo.toml',root/'Cargo.toml')
    for directory in ('runtime','runtime/images','build','target/release'):
        (root/directory).mkdir(parents=True,exist_ok=True)
    for directory in ('build/native-mapping-n0','build/sparse-read-before','build/memory-footprint-n0','build/startup-preparation-s0'):
        (root/directory).symlink_to(host/directory,target_is_directory=True)
    for filename in ('runtime/images/guest-root.ext4',):
        (root/filename).symlink_to(host/filename)
    for filename in ('build/kernel-basic/arch/x86/boot/bzImage','build/kernel-kasan/arch/x86/boot/bzImage',
                     'build/qemu/qemu-system-x86_64','build/agentenv-durable-target/release/uvm-ublk-daemon',
                     'target/release/idax-overlaybd','target/release/comparison-overlaybd-fixture'):
        (root/filename).parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(host/filename,root/filename)
    for filename in ('build/native-mapping-probe.so','build/native-cache-probe','build/source-windows.so'):
        shutil.copy2(host/filename,root/filename)
    # The host's two small tools and their runtime libraries are supplied in the
    # owned lab package. Existing guest system binaries keep their own paths.
    if (package/'offline').exists():shutil.copytree(package/'offline',root/'build/checkpoint-offline')
    shutil.copytree(package/'lib','/mnt/lab/lib')
    shutil.copytree(package/'seabios','/usr/share/seabios',dirs_exist_ok=True)
    shutil.copytree(package/'qemu','/usr/share/qemu',dirs_exist_ok=True)
    for binary in (package/'bin').iterdir(): shutil.copyfile(binary,Path('/usr/local/bin')/binary.name)
    for binary in (package/'bin').iterdir(): (Path('/usr/local/bin')/binary.name).chmod(0o755)
    Path('/usr/local/bin/sudo').write_text('#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n')
    Path('/usr/local/bin/sudo').chmod(0o755)
    os.environ['LD_LIBRARY_PATH']='/mnt/lab/lib'
    os.environ['PATH']='/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin'
    os.environ['IDAX_HOST_GOVERNOR']=(package/'governor').read_text().strip()
    resource.setrlimit(resource.RLIMIT_MEMLOCK,(resource.RLIM_INFINITY,resource.RLIM_INFINITY))
    resource.setrlimit(resource.RLIMIT_NOFILE,(65536,65536))
    os.chdir(root)
    config=Path('/proc/config.gz')
    run('gzip','-dc',config,stdout=open('/out/host.config','w'))
    channel.send('READY',dict(kernel=os.uname().release,cpus=os.cpu_count(),root=str(root)))
    while True:
        request=channel.receive('COMMAND')
        if request['operation']=='stop':
            channel.send('RESULT',dict(stopped=True))
            break
        if request['operation']=='stage-fixtures':
            if request.get('layout')=='checkpoint':
                Path('/mnt/fixture').mkdir(exist_ok=True)
                run('mount','-t','ext4','-o','ro,noload','/dev/vdc','/mnt/fixture')
                (root/'build/checkpoint-fixtures').symlink_to('/mnt/fixture',target_is_directory=True)
                channel.send('RESULT',dict(source_device='/dev/vdc',mount='ro,noload',layout='checkpoint'))
                continue
            destination=root/'build/sparse-agent-fixtures'
            if request.get('reuse'):
                Path('/mnt/fixture').mkdir(exist_ok=True)
                run('mount','-t','ext4','-o','ro,noload','/dev/vdc','/mnt/fixture')
                destination.symlink_to('/mnt/fixture/project/build/sparse-agent-fixtures',target_is_directory=True)
                channel.send('RESULT',dict(staged=request['tasks'],source_device='/dev/vdc',mount='ro,noload'))
                continue
            destination.mkdir(exist_ok=True)
            for task in request['tasks']:
                source=host/'build/sparse-agent-fixtures'/task
                target=destination/task
                target.mkdir()
                (target/'base.ext4').symlink_to(source/'base.ext4')
                shutil.copytree(source/'packed',target/'packed')
                config=json.loads((target/'packed/image.json').read_text())
                config['lowers']=[dict(file=str(target/'packed/base.data'))]
                config['resultFile']=str(target/'packed/result.txt')
                (target/'packed/image.json').write_text(json.dumps(config))
                fixture=json.loads((source/'fixture.json').read_text())
                fixture.update(raw=str(target/'base.ext4'),packed=str(target/'packed'))
                (target/'fixture.json').write_text(json.dumps(fixture))
            channel.send('RESULT',dict(staged=request['tasks']))
        elif request['operation']=='run':
            path=Path('/out')/request['log']
            with path.open('w') as stream:
                result=subprocess.run(request['command'],stdout=stream,stderr=subprocess.STDOUT)
            channel.send('RESULT',dict(returncode=result.returncode,log=str(path)))
        elif request['operation']=='read':
            channel.send('RESULT',dict(content=Path(request['path']).read_text()))
    run('sync')


if __name__=='__main__': main()
