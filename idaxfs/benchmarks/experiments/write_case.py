#!/usr/bin/env python3
"""One current write-transition sample with pinned CPUs and byte verification."""
import argparse
import fcntl
import os
from pathlib import Path
import runpy
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'benchmarks/support'))
import transaction as bench

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--system',choices=('idax','overlaybd'),default='idax')
    p.add_argument('--background',choices=('shared','per-upper','off'),default='shared')
    p.add_argument('--variant',choices=('mapped','pool-range','pool-huge','hot','unmapped','empty-ptes',
        'pool-huge-unmapped','pool-huge-empty-ptes'),default='mapped')
    p.add_argument('--write-bytes',type=int,choices=(4096,65536,262144),default=4096)
    p.add_argument('--completion',choices=('durable','memory'),default='durable')
    p.add_argument('--suite',choices=('checkpoint','sync'),default='checkpoint')
    p.add_argument('--guest-cpu',type=int,default=0)
    diagnostic=p.add_mutually_exclusive_group()
    diagnostic.add_argument('--profile',action='store_true')
    diagnostic.add_argument('--mechanism',action='store_true')
    diagnostic.add_argument('--allocations',action='store_true')
    diagnostic.add_argument('--latencies',action='store_true', help='separate per-pwrite latency diagnostic')
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args()
    if a.system == 'overlaybd' and (a.variant.startswith('pool-') or a.completion == 'memory'):
        p.error('pool preparation and memory completion require IDAX')
    os.environ['IDAX_HOST_WRITEBACK'] = a.background
    os.environ['IDAX_METRICS_IO'] = '1'
    lock=(ROOT/'build/p18-measure.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    subprocess.run(['cc','-O2','-Wall','-Wextra','-shared','-fPIC',str(ROOT/'benchmarks/workloads/write_profile.c'),'-o',str(ROOT/'build/p18-write-profile.so')],check=True)
    original=bench.run_one
    def run(parent,manifest,options,system):
        if a.suite == 'checkpoint':
            options.write_diagnostics=dict(variant=a.variant,profile=a.profile,syscalls=a.latencies,
                                          mechanism=a.mechanism,allocations=a.allocations,
                                          write_bytes=a.write_bytes,guest_cpu=a.guest_cpu)
        os.sync()
        return original(parent,manifest,options,system)
    bench.run_one=run
    os.environ['IDAX_BLOCK_TRANSPORT']='ublk'
    if a.suite == 'sync':
        os.environ['IDAX_BENCH_SYNC_CYCLES'] = '128'
        os.environ['IDAX_BENCH_DIRECT_VERIFY'] = '1'
        sys.argv=['case.py','--system',a.system,'--kind','write','--core','--write-modes','8',
                  '--threads','1,4','--output',str(a.output.resolve())]
        runpy.run_path(str(Path(__file__).with_name('case.py')),run_name='__main__')
        return
    sys.argv=['case.py','--system',a.system,'--kind','large-immediate','--completion-mode',a.completion,
              '--output',str(a.output.resolve()),'--resource-detail']
    if a.system=='idax':sys.argv+=['--preserve-ept']
    runpy.run_path(str(Path(__file__).with_name('case.py')),run_name='__main__')

if __name__=='__main__':main()
