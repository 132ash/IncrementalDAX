#!/usr/bin/env python3
"""Shared input verification and immutable implementation snapshots."""
import argparse
import base64
import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[2]
TASKS=['prettier-6604','sphinx-7590','xarray-6992']
STRATEGIES=['grpo','bpo','tvcache-parallel']
DIRECTORIES=('linux/qemu','linux/idax','linux/host-kvm','linux/patches',
    'performance/scripts','benchmarks/support','benchmarks/guest','tests/guest/shared','src')
BINARIES=('build/qemu/qemu-system-x86_64','build/kernel-basic/arch/x86/boot/bzImage',
    'build/kernel-basic/.config','build/kernel-native-host/arch/x86/boot/bzImage',
    'build/kernel-native-host/.config','target/release/idax-overlaybd',
    'build/agentenv-durable-target/release/uvm-ublk-daemon',
    'build/native-mapping-probe.so','build/native-cache-probe','build/source-windows.so')


def save(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')


def byte_equal(a,b):
    with a.open('rb') as x,b.open('rb') as y:
        while True:
            left,right=x.read(1<<20),y.read(1<<20)
            if left!=right:return False
            if not left:return True


def attributes(path):
    st=path.stat()
    return dict(bytes=st.st_size,mtime_ns=st.st_mtime_ns,ctime_ns=st.st_ctime_ns,
                device=st.st_dev,inode=st.st_ino,mode=st.st_mode)


def retain_offline(source, destination, fixture):
    """Keep the catalogs actually produced by a threshold/feature pair."""
    paths=[source/'base-manifest.json',*sorted(source.glob('*.prepared'))]
    if not paths[0].is_file() or len(paths)==1:return
    destination.mkdir(parents=True,exist_ok=True)
    origin=destination/'origin.json'
    record=json.loads(origin.read_text()) if origin.exists() else dict(fixture=fixture,files=[])
    for path in paths:
        target=destination/path.name
        if target.exists():
            # Existing immutable prepared records have their own generation.
            # The runtime validates their policy and exact sealed source identity.
            if path.name=='base-manifest.json' and not byte_equal(path,target):
                raise ValueError('offline file layout changed: '+str(path))
            continue
        shutil.copy2(path,target)
        if not byte_equal(path,target):raise ValueError('offline copy differs')
        record['files'].append(dict(source=str(path),path=str(target),
                                    attributes=attributes(target),byte_equal=True))
    save(origin,record)


def freeze(destination):
    destination.mkdir(parents=True,exist_ok=False)
    paths=[p for name in DIRECTORIES for p in sorted((ROOT/name).rglob('*'))
           if p.is_file() and '__pycache__' not in p.parts]
    paths.extend(ROOT/name for name in (*BINARIES,'Cargo.toml','Cargo.lock'))
    for name in ('build/catalog-query.so','build/catalog-codec.so','build/catalog-runtime.so'):
        if (ROOT/name).exists():paths.append(ROOT/name)
    rows=[]
    for source in paths:
        relative=source.relative_to(ROOT);target=destination/relative
        target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,target)
        if not byte_equal(source,target):raise ValueError('snapshot copy differs: '+str(relative))
        rows.append(dict(path=str(relative),source=attributes(source),copy=attributes(target),byte_equal=True))
    save(destination/'inventory.json',dict(created_ns=time.time_ns(),verification='streaming byte comparison',files=rows))
    print('frozen',destination,len(rows),flush=True)


def verify_commands(task):
    source=ROOT.parent/'motivation/experiments/exp3-RL-fork/workloads'/f'{task}-rl-fork'
    saved=json.loads((ROOT/'performance/fixtures/rl-rollout'/f'{task}.json').read_text())
    original=json.loads((source/'agent-sampling.json').read_text())
    if saved['rollouts']!=json.loads((source/'rollouts.json').read_text()):
        raise ValueError('rollout paths differ')
    count=0
    for segment in saved['segments']:
        with (source/'segments'/segment['name']/'actions.tsv').open() as stream:
            rows=list(csv.DictReader(stream,delimiter='\t'))
        reference=[s['actions'] for s in original['segments'] if s['segment']==segment['name']][-1]
        if len(rows)!=len(reference) or len(rows)!=len(segment['actions']):raise ValueError('action count differs')
        for row,action,actual in zip(rows,reference,segment['actions']):
            command=action['command']
            wrapped="printf '%s' '"+base64.b64encode(command.encode()).decode()+"' | base64 -d | bash -o pipefail"
            if row['command'] not in (command,wrapped) or row['command']!=actual['command']:
                raise ValueError('original command differs')
            if row['step']!=actual['step'] or action['exit_code']!=actual['expected_exit']:
                raise ValueError('original action metadata differs')
            count+=1
    return dict(task=task,actions=count,commands_byte_equal=True,paths_equal=True)
