"""Full identical IDAX replay under legacy and fast reconnect, in one owned lab."""
import json
import os
from pathlib import Path
import time
from workload import ROOT, p4, instrument

instrument()
os.environ['IDAX_RESTORE_PREFAULT_BYTES']=str(16<<20)
root=ROOT/'results/runs'/('reconnect-ab-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()))
root.mkdir(parents=True)
Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
report=dict(phase='M1.5 reconnect A/B',passed=False,run=str(root.relative_to(ROOT)),runs=[])
try:
    path=root/'warm-idax';path.mkdir();p4.warm('idax',path)
    for number,policy in enumerate(('legacy','fast'),1):
        os.environ['IDAX_VSOCK_RECONNECT']=policy
        p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
        path=root/f'r{number}-idax';path.mkdir()
        row=p4.run_once('idax',number,path);row['reconnect_policy']=policy
        report['runs'].append(row)
    for source in (root/'r1-idax').glob('*/patch.diff'):
        assert source.read_bytes()==(root/'r2-idax'/source.relative_to(root/'r1-idax')).read_bytes()
    def exit_codes(row):
        return {(a['branch'],a['segment']):[s['exit_code'] for s in a['actions']] for a in row['actions']}
    assert exit_codes(report['runs'][0])==exit_codes(report['runs'][1])
    report['all_branch_patches_byte_equal']=True
    report['tool_exit_codes_equal']=True
    report['passed']=all(r['passed'] for r in report['runs'])
finally:
    (root/'result.json').write_text(json.dumps(report,indent=2)+'\n')
    (ROOT/'results/p4.json').write_text(json.dumps(report,indent=2)+'\n')
