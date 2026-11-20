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
    for directory in ('performance/scripts','performance/fixtures','benchmarks/support','benchmarks/guest',
                      'tests/guest/shared','linux/qemu'):
        shutil.copytree(host/directory,root/directory,ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copyfile(host/'Cargo.toml',root/'Cargo.toml')
    for directory in ('runtime','runtime/images','build','target/release'):
        (root/directory).mkdir(parents=True,exist_ok=True)
    for directory in ('build/kernel-basic','build/kernel-kasan','build/native-mapping-n0','build/qemu',
                      'build/agentenv-durable-target'):
        (root/directory).symlink_to(host/directory,target_is_directory=True)
    for filename in ('runtime/images/guest-root.ext4',
                     'target/release/idax-overlaybd','target/release/comparison-overlaybd-fixture'):
        (root/filename).symlink_to(host/filename)
    for filename in ('build/native-mapping-probe.so','build/native-cache-probe'):
        shutil.copy2(host/filename,root/filename)
    # The host's two small tools and their runtime libraries are supplied in the
    # owned lab package. Existing guest system binaries keep their own paths.
    package=next(Path('/host/runtime').glob('native-lab-*/package'))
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
    os.chdir(root)
    config=Path('/proc/config.gz')
    run('gzip','-dc',config,stdout=open('/out/host.config','w'))
    channel.send('READY',dict(kernel=os.uname().release,cpus=os.cpu_count(),root=str(root)))
    while True:
        request=channel.receive('COMMAND')
        if request['operation']=='stop':
            channel.send('RESULT',dict(stopped=True))
            break
        if request['operation']=='run':
            path=Path('/out')/request['log']
            with path.open('w') as stream:
                result=subprocess.run(request['command'],stdout=stream,stderr=subprocess.STDOUT)
            channel.send('RESULT',dict(returncode=result.returncode,log=str(path)))
        elif request['operation']=='read':
            channel.send('RESULT',dict(content=Path(request['path']).read_text()))
    run('sync')


if __name__=='__main__': main()
