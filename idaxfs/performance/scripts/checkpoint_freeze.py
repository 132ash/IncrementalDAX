#!/usr/bin/env python3
"""Freeze a checkpoint implementation and verify every copy directly."""
import argparse
import json
from pathlib import Path
import shutil


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name');parser.add_argument('--inventory',type=Path,required=True)
    parser.add_argument('--dependencies',action='store_true')
    args=parser.parse_args();root=Path(__file__).resolve().parents[2]
    if not args.name.replace('-','').isalnum():raise ValueError('invalid freeze name')
    target=root/'build'/('checkpoint-latency-'+args.name);target.mkdir()
    origins=[]
    for directory in ('linux/qemu','linux/idax','linux/patches','performance/scripts','benchmarks/support','benchmarks/guest','tests/guest/shared','src'):
        shutil.copytree(root/directory,target/directory,ignore=shutil.ignore_patterns('__pycache__'))
    for name in ('build/kernel-basic/arch/x86/boot/bzImage','build/kernel-kasan/arch/x86/boot/bzImage',
                 'build/qemu/qemu-system-x86_64','target/release/idax-overlaybd',
                 'target/release/comparison-overlaybd-fixture','build/agentenv-durable-target/release/uvm-ublk-daemon',
                 'build/source-windows.so','build/native-mapping-probe.so','build/native-cache-probe'):
        (target/name).parent.mkdir(parents=True,exist_ok=True);shutil.copy2(root/name,target/name)
    for name in ('Cargo.toml','Cargo.lock','env.sh','build/kernel-basic/.config','build/kernel-kasan/.config'):
        (target/name).parent.mkdir(parents=True,exist_ok=True);shutil.copy2(root/name,target/name)
    if args.dependencies:
        for name in ('overlaybd','ublk'):
            source=root.parent/'baselines/AgentENV/storage'/name
            destination=target/'dependencies'/name
            destination.mkdir(parents=True)
            shutil.copytree(source/'src',destination/'src')
            shutil.copy2(source/'Cargo.toml',destination/'Cargo.toml')
            origins.append((destination,source))
    inventory=[]
    for copy in sorted(p for p in target.rglob('*') if p.is_file()):
        source=root/copy.relative_to(target)
        for destination,original in origins:
            if copy.is_relative_to(destination):source=original/copy.relative_to(destination);break
        st=source.stat()
        with source.open('rb') as a,copy.open('rb') as b:
            while True:
                original=a.read(1<<20);duplicate=b.read(1<<20)
                assert original==duplicate,(source,copy)
                if not original:break
        inventory.append(dict(path=str(source),frozen=str(copy),bytes=st.st_size,mtime_ns=st.st_mtime_ns,byte_equal=True))
    args.inventory.parent.mkdir(parents=True,exist_ok=True)
    args.inventory.write_text(json.dumps(inventory,indent=2)+'\n')
    print(target,len(inventory),'direct byte comparisons passed')


if __name__=='__main__':main()
