"""Hold fast reconnect fixed and compare 16 MiB vs 128 KiB restore prefault."""
import json
import os
from pathlib import Path
import time
from workload import ROOT, p4, instrument

instrument()
os.environ['IDAX_VSOCK_RECONNECT']='fast'
root=ROOT/'results/runs'/('budget-ab-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()))
root.mkdir(parents=True)
Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
report=dict(phase='M1.5 restore budget A/B',passed=False,run=str(root.relative_to(ROOT)),runs=[])
try:
    path=root/'warm-idax';path.mkdir();p4.warm('idax',path)
    for number,budget in enumerate((16<<20,128<<10),1):
        os.environ['IDAX_RESTORE_PREFAULT_BYTES']=str(budget)
        p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
        path=root/f'r{number}-idax';path.mkdir()
        row=p4.run_once('idax',number,path);row['restore_prefault_bytes']=budget
        report['runs'].append(row)
    patches=list((root/'r1-idax').glob('*/patch.diff'));assert len(patches)==7
    for source in patches:
        assert source.read_bytes()==(root/'r2-idax'/source.relative_to(root/'r1-idax')).read_bytes()
    def exit_codes(row):
        return {(a['branch'],a['segment']):[s['exit_code'] for s in a['actions']] for a in row['actions']}
    assert exit_codes(report['runs'][0])==exit_codes(report['runs'][1])
    report.update(all_branch_patches_byte_equal=True,tool_exit_codes_equal=True)
    report['passed']=all(r['passed'] for r in report['runs'])
finally:
    (root/'result.json').write_text(json.dumps(report,indent=2)+'\n')
    (ROOT/'results/p4.json').write_text(json.dumps(report,indent=2)+'\n')
