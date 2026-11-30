#!/usr/bin/env python3
"""Build ext4 in coaccess order and verify bytes, metadata and hardlinks."""
import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time


def run(*args):subprocess.run(list(map(str,args)),check=True)


def spans(rows,size):
    merged=[]
    for r in sorted(rows,key=lambda r:r['logical']):
        b,e=r['logical'],min(size,r['logical']+r['length'])
        if merged and b<=merged[-1][1]:merged[-1][1]=max(e,merged[-1][1])
        elif b<e:merged.append([b,e])
    return merged


def attributes(src,dst):
    st=src.lstat();os.chown(dst,st.st_uid,st.st_gid,follow_symlinks=False)
    shutil.copystat(src,dst,follow_symlinks=False)


def copy_ranges(src,dst,ranges):
    with src.open('rb',buffering=0) as source,dst.open('r+b',buffering=0) as target:
        for begin,end in ranges:
            for offset in range(begin,end,1<<20):
                data=os.pread(source.fileno(),min(1<<20,end-offset),offset)
                if not data:raise IOError('short layout source')
                done=0
                while done<len(data):done+=os.pwrite(target.fileno(),data[done:],offset+done)
        os.fsync(target.fileno())


def main():
    p=argparse.ArgumentParser();p.add_argument('--source',type=Path,required=True);p.add_argument('--training',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--mode',choices=['files','ranges'],default='files')
    a=p.parse_args();a.output.mkdir(parents=True,exist_ok=False);start=time.perf_counter_ns()
    source=a.output/'source';target=a.output/'target';source.mkdir();target.mkdir()
    raw=a.output/'base.ext4';raw.touch();os.truncate(raw,a.source.stat().st_size)
    run('mkfs.ext4','-q','-F','-b','4096','-E','lazy_itable_init=0,lazy_journal_init=0,packed_meta_blocks=1',raw)
    mounted=[]
    try:
        run('mount','-o','loop,ro,noload',a.source,source);mounted.append(source)
        run('mount','-o','loop,nodelalloc',raw,target);mounted.append(target)
        device=next(line.split()[0] for line in Path('/proc/mounts').read_text().splitlines() if line.split()[1]==str(target.resolve()))
        knobs=Path('/sys/fs/ext4')/Path(device).name
        if (knobs/'mb_group_prealloc').exists():(knobs/'mb_group_prealloc').write_text('0')
        training=json.loads(a.training.read_text())['common_cache']['instances'][0]['files']
        heat={r['file']:r['ranges'] for r in training}
        dirs=[];files=[];symlinks=[];special=[]
        for directory,names,entries in os.walk(source,followlinks=False):
            for name in sorted(names+entries):
                src=Path(directory)/name;rel=src.relative_to(source);st=src.lstat()
                if stat.S_ISDIR(st.st_mode):dirs.append(rel);(target/rel).mkdir(exist_ok=True)
                elif stat.S_ISLNK(st.st_mode):symlinks.append(rel)
                elif stat.S_ISREG(st.st_mode):files.append(rel)
                else:special.append(rel)
        staging=target/'.idax-layout-staging';staging.mkdir()
        canonical={};aliases={};records=[]
        for rel in files:
            src=source/rel;st=src.stat();key=(st.st_dev,st.st_ino)
            if key in canonical:aliases[rel]=canonical[key];continue
            canonical[key]=rel;records.append((rel,st))
        # All hot files get consecutive allocation from one temporary directory.
        ordered=sorted(records,key=lambda r:(str(r[0]) not in heat, str(r[0])))
        for n,(rel,st) in enumerate(ordered):
            temporary=staging/str(n);temporary.touch();os.truncate(temporary,st.st_size)
            os.link(temporary,target/rel);temporary.unlink()
        hot_bytes=0
        if a.mode=='files':
            for rel,st in ordered:
                copy_ranges(source/rel,target/rel,[(0,st.st_size)])
                if str(rel) in heat:hot_bytes+=st.st_size
        else:
            for rel,st in ordered:
                selected=spans(heat.get(str(rel),[]),st.st_size)
                copy_ranges(source/rel,target/rel,selected);hot_bytes+=sum(e-b for b,e in selected)
            for rel,st in ordered:
                selected=spans(heat.get(str(rel),[]),st.st_size);cold=[];cursor=0
                for begin,end in [*selected,(st.st_size,st.st_size)]:
                    if cursor<begin:cold.append((cursor,begin))
                    cursor=end
                copy_ranges(source/rel,target/rel,cold)
        staging.rmdir()
        for rel,origin in aliases.items():os.link(target/origin,target/rel)
        for rel in symlinks:os.symlink(os.readlink(source/rel),target/rel)
        for rel in special:
            st=(source/rel).lstat();os.mknod(target/rel,st.st_mode,st.st_rdev)
        for rel in [*files,*symlinks,*special,*reversed(dirs)]:attributes(source/rel,target/rel)
        attributes(source,target)
        os.sync();copied=time.perf_counter_ns()
        verified=0
        for rel,st in records:
            with (source/rel).open('rb') as left,(target/rel).open('rb') as right:
                while True:
                    data=left.read(1<<20);other=right.read(1<<20)
                    if data!=other:raise AssertionError(str(rel))
                    if not data:break
                    verified+=len(data)
        for rel in [*files,*symlinks,*special,*dirs]:
            left,right=(source/rel).lstat(),(target/rel).lstat()
            for field in ('st_mode','st_uid','st_gid','st_mtime_ns'):
                if getattr(left,field)!=getattr(right,field):raise AssertionError((str(rel),field))
            if rel in aliases:assert (target/rel).stat().st_ino==(target/aliases[rel]).stat().st_ino
            if stat.S_ISLNK(left.st_mode):assert os.readlink(source/rel)==os.readlink(target/rel)
            assert {k:os.getxattr(source/rel,k,follow_symlinks=False) for k in os.listxattr(source/rel,follow_symlinks=False)}=={k:os.getxattr(target/rel,k,follow_symlinks=False) for k in os.listxattr(target/rel,follow_symlinks=False)}
        result=dict(mode=a.mode,training=str(a.training),source=str(a.source),files=len(files),unique_files=len(records),hardlinks=len(aliases),
            hot_files=len(heat),hot_allocated_bytes=hot_bytes,byte_equal=True,verified_bytes=verified,metadata_equal=True,
            copy_ns=copied-start,verify_ns=time.perf_counter_ns()-copied,image_bytes=raw.stat().st_size)
        (a.output/'layout.json').write_text(json.dumps(result,indent=2)+'\n')
        print(json.dumps(result),flush=True)
    finally:
        for mount in reversed(mounted):run('umount',mount)
    source.rmdir();target.rmdir()

if __name__=='__main__':main()
