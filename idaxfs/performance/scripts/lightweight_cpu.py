#!/usr/bin/env python3
"""Run one paired experiment with a recorded and restored host CPU policy."""
import argparse
import json
from pathlib import Path
import subprocess
import time

CPUS=list(range(0,48,2))
SETTER='''import json,sys
from pathlib import Path
for cpu,value in json.load(sys.stdin).items():
 p=Path('/sys/devices/system/cpu')/('cpu'+str(int(cpu)))/'cpufreq'
 if 'scaling_min_freq' in value:
  current=int((p/'scaling_min_freq').read_text())
  (p/'scaling_min_freq').write_text(str(min(current,int(value['scaling_min_freq']))))
  (p/'scaling_max_freq').write_text(str(value['scaling_max_freq']))
  (p/'scaling_min_freq').write_text(str(value['scaling_min_freq']))
 (p/'scaling_governor').write_text(value['scaling_governor'])
'''


def state():
    return {cpu:{name:(Path('/sys/devices/system/cpu')/f'cpu{cpu}'/'cpufreq'/name).read_text().strip()
        for name in ('scaling_governor','scaling_min_freq','scaling_max_freq','scaling_cur_freq')} for cpu in CPUS}


def set_policy(values):
    subprocess.run(['sudo','-n','python3','-c',SETTER],input=json.dumps(values),text=True,check=True)


def paired_policy(roots):
    policies=[]
    for root in roots:
        path=root.with_name(root.name+'-cpu.json')
        value=json.loads(path.read_text())
        if value.get('returncode')!=0:raise ValueError('CPU wrapper did not complete: '+str(path))
        keys=('scaling_governor','scaling_min_freq','scaling_max_freq')
        if any(value['before'][cpu][k]!=value['restored'][cpu][k]
               for cpu in value['before'] for k in keys):
            raise ValueError('CPU policy was not restored: '+str(path))
        policies.append({cpu:{k:v[k] for k in keys} for cpu,v in value['active'].items()})
    if any(v!=policies[0] for v in policies[1:]):raise ValueError('paired CPU policies differ')
    return policies[0]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--record',type=Path,required=True)
    p.add_argument('--frequency-khz',type=int,help='fixed available non-boost CPU frequency for both sides')
    p.add_argument('command',nargs=argparse.REMAINDER)
    args=p.parse_args()
    command=args.command[1:] if args.command[:1]==['--'] else args.command
    if not command:p.error('a command is required')
    args.record.parent.mkdir(parents=True,exist_ok=True)
    if args.record.exists():raise FileExistsError(args.record)
    if args.frequency_khz is not None:
        for cpu in CPUS:
            available=(Path('/sys/devices/system/cpu')/f'cpu{cpu}'/'cpufreq/scaling_available_frequencies')
            values=list(map(int,available.read_text().split()))
            if args.frequency_khz not in values or args.frequency_khz==max(values):
                p.error('select an available frequency below the boost state')
    before=state();result=dict(command=command,before=before,start_ns=time.time_ns())
    result['frequency_khz']=args.frequency_khz
    args.record.write_text(json.dumps(result,indent=2)+'\n')
    try:
        selected={cpu:dict(scaling_governor='performance') for cpu in CPUS}
        if args.frequency_khz is not None:
            for value in selected.values():
                value.update(scaling_min_freq=args.frequency_khz,scaling_max_freq=args.frequency_khz)
        set_policy(selected)
        result['active']=state()
        assert all(v['scaling_governor']=='performance' for v in result['active'].values())
        if args.frequency_khz is not None:
            assert all(int(v[k])==args.frequency_khz for v in result['active'].values()
                       for k in ('scaling_min_freq','scaling_max_freq'))
        args.record.write_text(json.dumps(result,indent=2)+'\n')
        result['returncode']=subprocess.run(command).returncode
    finally:
        result['at_end']=state()
        set_policy({cpu:{k:v[k] for k in ('scaling_governor','scaling_min_freq','scaling_max_freq')}
                    for cpu,v in before.items()})
        result['restored']=state();result['end_ns']=time.time_ns()
        assert all(result['restored'][cpu][k]==before[cpu][k] for cpu in CPUS
                   for k in ('scaling_governor','scaling_min_freq','scaling_max_freq'))
        args.record.write_text(json.dumps(result,indent=2)+'\n')
    raise SystemExit(result['returncode'])


if __name__=='__main__':main()
