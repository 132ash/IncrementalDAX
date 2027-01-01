#!/usr/bin/env python3
"""Owned outer VM only supplies the patched host; all tested guests use FC."""
import json
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import re
import time
import sys
from build_manifest import load_manifest

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent


def run(*args, **kwargs):
    return subprocess.run(list(map(str,args)), check=True, **kwargs)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase',choices=['overlay_lifecycle','shared_mapping','idax_lifecycle','snapshot_isolation','compaction'],default='shared_mapping')
    parser.add_argument('--output-dir',type=Path,default=ROOT/'results')
    parser.add_argument('--test-script',default='')
    parser.add_argument('--env',action='append',default=[],metavar='IDAX_NAME=VALUE',
        help='explicitly forward an IDAX experiment setting into the owned L1')
    args=parser.parse_args()
    load_manifest(ROOT/'build/integrated/build-manifest.json', 'integrated')
    environment={}
    for entry in args.env:
        key,separator,value=entry.partition('=')
        if not separator or not re.fullmatch(r'IDAX_[A-Z0-9_]+',key):parser.error('--env requires IDAX_NAME=VALUE')
        environment[key]=value
    if args.phase == 'compaction':
        sys.path.insert(0, str(ROOT.parent))
        from evaluation.workloads.inputs import rollout_workload
        image = rollout_workload("xarrayclean")["spec"]["image"]["reference"]
        environment["IDAX_COMPACTION_IMAGE"] = image
    if args.test_script:
        script=(ROOT/args.test_script).resolve()
        assert script.is_file() and script.is_relative_to(ROOT), 'test script must be inside sandbox tree'
        args.test_script=str(script.relative_to(ROOT))
    stamp = time.strftime('%Y%m%d-%H%M%S',time.gmtime())
    output = args.output_dir.resolve() / 'runs' / ('lab-'+stamp)
    output.mkdir(parents=True)
    work = ROOT / 'runtime' / ('lab-'+stamp)
    work.mkdir(parents=True)
    initrd = work / 'initramfs'
    for directory in ('bin','dev','proc','sys','newroot'):
        (initrd / directory).mkdir(parents=True)
    shutil.copy2('/usr/bin/busybox',initrd / 'bin/busybox')
    for name in ('sh','mount','mkdir','sleep','switch_root','poweroff'):
        (initrd / 'bin' / name).symlink_to('busybox')
    (initrd/'init').write_text('''#!/bin/sh
EXPERIMENT_ENV
export PATH=/bin
mount -t devtmpfs devtmpfs /dev
mount -t ext4 /dev/vda /newroot
mkdir -p /newroot/host /newroot/out /newroot/mnt
mount -t 9p -o trans=virtio,version=9p2000.L,ro host /newroot/host
mount -t 9p -o trans=virtio,version=9p2000.L out /newroot/out
exec switch_root /newroot /bin/bash /host/scripts/lab-init.sh PHASE TEST_SCRIPT
'''.replace('PHASE',args.phase).replace('TEST_SCRIPT',__import__('shlex').quote(args.test_script))
        .replace('EXPERIMENT_ENV','\n'.join('export '+key+'='+__import__('shlex').quote(value) for key,value in environment.items())))
    (initrd/'init').chmod(0o755)
    entries=['.']+[str(p.relative_to(initrd)) for p in sorted(initrd.rglob('*'))]
    with (work/'initrd.cpio').open('wb') as stream:
        run('cpio','-o','-H','newc','--quiet',cwd=initrd,input=('\n'.join(entries)+'\n').encode(),stdout=stream)
    run('qemu-img','create','-q','-f','qcow2','-F','raw','-b',REPO/'idaxfs/runtime/images/guest-root.ext4',work/'root.qcow2')
    with (work/'scratch.ext4').open('wb') as stream:
        stream.truncate((64 if args.phase=='compaction' else 8)<<30)
    run('mkfs.ext4','-q','-F',work/'scratch.ext4')
    kernel=ROOT/'build/integrated/kernel-host/arch/x86/boot/bzImage'
    package=ROOT/'build/lab-package'
    (package/'lib').mkdir(parents=True,exist_ok=True)
    (package/'bin').mkdir(exist_ok=True)
    shutil.copy2(REPO/'evaluation/workloads/runner/backends.py', package/'backends.py')
    binaries=[ROOT/'build/integrated/cargo/release'/name for name in ('server','aenv','uvm-ublk-daemon','idax-native')]
    binaries.append(Path('/usr/sbin/xtables-legacy-multi'))
    for name in ('curl','jq','sudo','umoci','zstd'):
        binary=Path(shutil.which(name))
        shutil.copy2(binary,package/'bin'/name)
        binaries.append(binary)
    for binary in binaries:
        libraries=subprocess.run(['ldd',str(binary)],capture_output=True,text=True).stdout
        for name in re.findall(r'(?:=>\s+|^\s*)(/\S+)',libraries,re.M):
            source=Path(name)
            if source.is_file():shutil.copyfile(source,package/'lib'/source.name)
    shutil.copy2('/usr/sbin/xtables-legacy-multi',package/'bin/xtables-legacy-multi')
    shutil.copytree('/usr/lib/x86_64-linux-gnu/xtables',package/'xtables',dirs_exist_ok=True)
    if args.phase!='shared_mapping':
        (ROOT/'runtime/aenv/image-cache').mkdir(parents=True,exist_ok=True)
        run('sudo','-n','cp','-a',ROOT/'runtime/aenv/image-cache',package)
        run('sudo','-n','chmod','-R','a+rX',package/'image-cache')
    cpus=16 if args.phase=='compaction' else 8
    ram=24576 if args.phase=='compaction' else 8192
    (output/'environment.json').write_text(json.dumps({'outer_host':os.uname().release,
        'lab_kernel':str(kernel),'lab_kernel_bytes':kernel.stat().st_size,'lab_kernel_mtime_ns':kernel.stat().st_mtime_ns,
        'tested_vmm':'Firecracker','cpus':cpus,'ram_mib':ram,'experiment_environment':environment},indent=2)+'\n')
    process=None
    try:
        with (output/'host.log').open('wb') as stream:
            cpu_set={int(n) for n in os.environ.get('IDAX_LAB_CPUSET','').split(',') if n}
            process=subprocess.Popen(['/usr/bin/qemu-system-x86_64','-machine','q35,accel=kvm,mem-merge=off',
                '-cpu','host','-m',str(ram),'-smp',str(cpus),'-kernel',str(kernel),'-initrd',str(work/'initrd.cpio'),
                '-append','console=ttyS0 panic=-1 nokaslr quiet','-nographic','-no-reboot','-nodefaults','-serial','stdio','-monitor','none',
                '-drive',f'file={work}/root.qcow2,format=qcow2,if=virtio',
                '-drive',f'file={work}/scratch.ext4,format=raw,if=virtio,cache=none',
                '-fsdev',f'local,id=host,path={ROOT},security_model=none,readonly=on',
                '-device','virtio-9p-pci,fsdev=host,mount_tag=host',
                '-fsdev',f'local,id=out,path={output},security_model=none',
                '-device','virtio-9p-pci,fsdev=out,mount_tag=out',
                '-netdev','user,id=net0','-device','virtio-net-pci,netdev=net0'],stdout=stream,stderr=subprocess.STDOUT,
                preexec_fn=(lambda:os.sched_setaffinity(0,cpu_set)) if cpu_set else None)
            process.wait(timeout=7200 if args.phase=='compaction' else 600)
        report=json.loads((output/f'results/{args.phase}.json').read_text())
        report['run']=str(output.relative_to(ROOT))+'/'+report.get('run','results')
        report['host']='owned nested KVM host with IDAX source mapping'
        (args.output_dir/f'{args.phase}-lab.json').write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps({k:v for k,v in report.items() if k!='runs'},indent=2))
        assert report['passed'], args.phase+' acceptance failed'
    finally:
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill();process.wait()
        shutil.rmtree(work)


if __name__=='__main__':
    main()
