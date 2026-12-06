"""Reuse M1's exact 104-command graph with optional fork timing collection."""
import json
import os
from pathlib import Path
import sys
import time

ROOT=Path('/mnt/IDAX_sandbox')
sys.path.insert(0,str(ROOT/'tests'))
sys.path.insert(0,str(ROOT/'scripts'))
import p4


def instrument():
    original=p4.start_service
    def start_service(mode, output, cgroup):
        os.environ['IDAX_FORK_TIMELINE']=str(output/'fork-timeline.jsonl')
        return original(mode, output, cgroup)
    p4.start_service=start_service


def phase1():
    os.environ['IDAX_VSOCK_RECONNECT']='legacy'
    os.environ['IDAX_RESTORE_PREFAULT_BYTES']=str(16<<20)
    instrument()
    # One complete unoptimized sample per mode is enough to identify stages;
    # formal acceptance always uses the original alternating four-run main.
    root=ROOT/'results/runs'/('phase1-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()))
    root.mkdir(parents=True)
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    report=dict(phase='M1.5 Phase 1',passed=False,run=str(root.relative_to(ROOT)),runs=[])
    try:
        for mode in ('overlaybd','idax'):
            path=root/('warm-'+mode);path.mkdir();p4.warm(mode,path)
        for mode in ('overlaybd','idax'):
            p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
            path=root/('r1-'+mode);path.mkdir()
            report['runs'].append(p4.run_once(mode,1,path))
        report['passed']=all(r['passed'] for r in report['runs'])
    finally:
        (root/'result.json').write_text(json.dumps(report,indent=2)+'\n')
        (ROOT/'results/p4.json').write_text(json.dumps(report,indent=2)+'\n')


if __name__=='__main__':
    phase1()
