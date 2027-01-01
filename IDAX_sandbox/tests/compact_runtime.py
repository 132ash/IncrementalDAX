#!/usr/bin/env python3
"""Manage the nested compaction lab and its isolated server."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from overlay_lifecycle import ROOT,ENV
from lifecycle import http,processes
sys.path.insert(0,str(ROOT/'scripts'))

HOME_ROOT=ROOT/'runtime/aenv'
WORK=HOME_ROOT/'firecracker-work'
IMAGE = os.environ["IDAX_COMPACTION_IMAGE"]


def cli(*args):
    process=subprocess.run([str(ROOT/'build/integrated/cargo/release/aenv'),*args],env=ENV,
        capture_output=True,text=True,timeout=1800)
    if process.returncode:raise RuntimeError(process.stderr.strip())
    return process.stdout.strip()


def locate(sid):
    for pid in processes():
        try:
            if '/'+sid+'/' in os.readlink(f'/proc/{pid}/fd/1'):
                directory=Path(f'/proc/{pid}/cwd').resolve()
                if (directory/'firecracker.socket').is_socket():return dict(sid=sid,pid=pid,work=directory)
        except OSError:pass
    raise RuntimeError('Firecracker process not found for '+sid)


def start():
    sid=cli('start','--cold','-d','--timeout','7200','--cpu','2','--memory','2048',IMAGE)
    return locate(sid)


def start_service(mode,output,cgroup):
    subprocess.run([sys.executable,str(ROOT/'scripts/configure.py'),'--mode',mode],check=True,stdout=subprocess.DEVNULL)
    log=(output/'server.log').open('wb')
    def enter(): (cgroup/'cgroup.procs').write_text(str(os.getpid()))
    server=subprocess.Popen([str(ROOT/'build/integrated/cargo/release/server'),'--config',str(ROOT/f'runtime/{mode}.toml')],
        stdout=log,stderr=subprocess.STDOUT,preexec_fn=enter)
    deadline=time.monotonic()+45
    while True:
        if server.poll() is not None:raise RuntimeError('service startup failed; see '+str(output/'server.log'))
        try:http('/sandboxes');break
        except Exception:
            if time.monotonic()>deadline:raise
            time.sleep(.1)
    return server,log


def stop_service(server,log,cgroup):
    server.terminate()
    try:server.wait(timeout=15)
    except subprocess.TimeoutExpired:server.kill();server.wait()
    log.close()
    deadline=time.monotonic()+10
    while (cgroup/'cgroup.procs').read_text().strip() and time.monotonic()<deadline:time.sleep(.1)
    assert not (cgroup/'cgroup.procs').read_text().strip(),'service left cgroup processes'


def capture_timings():
    result=[]
    for path in WORK.glob('managed-snapshots/**/capture-timing.json'):
        value=json.loads(path.read_text());value['path']=str(path);result.append(value)
    return result


def clear_owned_snapshots():
    for name in ('snapshot-store','snapshot-local-cache','firecracker-work/managed-snapshots'):
        path=HOME_ROOT/name
        if path.exists():shutil.rmtree(path)


def warm(mode,output):
    cgroup=Path('/sys/fs/cgroup')/('idax-m1-warm-'+mode);cgroup.mkdir()
    server,log=start_service(mode,output,cgroup)
    try:
        instance=start();cli('delete',instance['sid'])
    finally:stop_service(server,log,cgroup);cgroup.rmdir()
