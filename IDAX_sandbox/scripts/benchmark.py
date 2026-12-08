#!/usr/bin/env python3
"""Own frequency/KSM changes for the four alternating workload runs."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import argparse

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir',type=Path,default=ROOT/'results')
    parser.add_argument('--test-script',default='')
    parser.add_argument('--env',action='append',default=[],metavar='IDAX_NAME=VALUE')
    args=parser.parse_args()
    args.output_dir.mkdir(parents=True,exist_ok=True)
    assert os.geteuid()==0,'run with sudo'
    cpus=list(range(16,48,2)) # sixteen physical cores on socket 0
    policies=set()
    for cpu in cpus:
        siblings=(Path(f'/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list')).read_text().strip()
        for sibling in siblings.split(','):
            assert '-' not in sibling,'expand topology before using this host'
            policies.add(Path(f'/sys/devices/system/cpu/cpufreq/policy{sibling}'))
    saved={str(p):{name:(p/name).read_text().strip() for name in ('scaling_min_freq','scaling_max_freq','scaling_governor')} for p in policies}
    ksm=Path('/sys/kernel/mm/ksm/run');prior_ksm=ksm.read_text()
    record=dict(cpus=cpus,requested_khz=2000000,policies=saved,ksm_before=prior_ksm.strip(),ksm_during=0)
    record_path=args.output_dir/'benchmark-host.json';record_path.write_text(json.dumps(record,indent=2)+'\n')
    def terminate(*_):raise SystemExit(130)
    signal.signal(signal.SIGTERM,terminate)
    try:
        for policy in policies:
            (policy/'scaling_max_freq').write_text('2000000')
            (policy/'scaling_min_freq').write_text('2000000')
        ksm.write_text('0')
        record['configured']={str(p):{key:(p/key).read_text().strip() for key in ('scaling_min_freq','scaling_max_freq','scaling_cur_freq')} for p in policies}
        record_path.write_text(json.dumps(record,indent=2)+'\n')
        subprocess.run([sys.executable,str(ROOT/'scripts/lab.py'),'--phase','p4',
            '--output-dir',str(args.output_dir),'--test-script',args.test_script,
            *[arg for entry in args.env for arg in ('--env',entry)]],check=True,
            env=dict(os.environ,IDAX_LAB_CPUSET=','.join(map(str,cpus))))
    finally:
        for policy,values in saved.items():
            p=Path(policy)
            (p/'scaling_min_freq').write_text(values['scaling_min_freq'])
            (p/'scaling_max_freq').write_text(values['scaling_max_freq'])
        ksm.write_text(prior_ksm)
        # acpi-cpufreq policy updates may settle just after the final write.
        deadline=time.monotonic()+2
        while True:
            record['restored']=all((Path(p)/key).read_text().strip()==value for p,values in saved.items() for key,value in values.items()) and ksm.read_text().strip()==prior_ksm.strip()
            if record['restored'] or time.monotonic()>=deadline:break
            time.sleep(.05)
        record_path.write_text(json.dumps(record,indent=2)+'\n')


if __name__=='__main__':main()
