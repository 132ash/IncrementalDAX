"""Sensitivity, KSM convergence and noisy-sibling suites on the same runtime."""
import argparse
import asyncio
import json
from pathlib import Path
import time

from evaluation_runtime import run_case,write_json
from monitor_profiles import add_monitor_argument
from run_evaluation_matrix import default_plan,execute_matrix,statistics_of
from workload_registry import load_registry,prepare_admitted

PARAMETERS={
    'IDAX_SHORT_READ_MAX':(65536,262144,524288,2097152),
    'IDAX_COMPACT_MIN_LIVENESS':(.15,.30,.50,.70),
    'IDAX_COMPACT_MAX_SOURCES':(4,8,16,24,64),
    'IDAX_RESTORE_PREFAULT_BYTES':(0,65536,131072,1048576,16777216),
}


def sensitivity_cases(workload, rounds=3, *, parameters=None, values=None, **options):
    selected=list(PARAMETERS) if parameters is None else parameters
    if not selected or set(selected)-PARAMETERS.keys():raise ValueError('unknown/empty sensitivity parameters')
    if values is not None:
        if (len(selected)!=1 or not values or len(set(values))!=len(values) or
                any(v not in PARAMETERS[selected[0]] for v in values)):
            raise ValueError('values must be a nonempty unique subset of one sensitivity axis')
    rows=[]
    for round_number in range(1,rounds+1):
        variants=[(name,value) for name in selected for value in (values if values is not None else PARAMETERS[name])]
        if round_number%2==0:variants.reverse()
        for name,value in variants:
            rows.append(dict(backend='idax-full',workload=workload,workloads=[workload],rollout='sensitivity',
                round=round_number,parameter=name,parameter_value=value,env={name:str(value)},
                case_id=f'{round_number}-{name}-{value}',**options))
    return rows


def convergence_cases(workload,**options):
    return [dict(backend=backend,ksm=policy,workload=workload,workloads=[workload],rollout='ksm-convergence',
                 case_id=backend+'-'+policy,round=1,**options)
            for backend,policy in (('overlaybd-ksm','default'),('overlaybd-ksm','aggressive'),('idax-full','default'))]


async def convergence_series(sample, *, seconds=120,interval=1,sleep=asyncio.sleep,clock=time.monotonic):
    if seconds<0 or interval<=0 or seconds%interval:raise ValueError('invalid convergence interval')
    started=clock();rows=[]
    for t in range(0,seconds+1,interval):
        delay=started+t-clock()
        if delay>0:await sleep(delay)
        value=sample()
        if any(k not in value for k in ('memory_current','ksmd_cpu_usec','pages_sharing')):raise ValueError('incomplete convergence sample')
        row=dict(t_seconds=t,observed_elapsed_s=clock()-started,**value)
        previous=rows[-1] if rows else None
        elapsed=row['observed_elapsed_s']-previous['observed_elapsed_s'] if previous else 0
        row['ksmd_cpu_percent']=(row['ksmd_cpu_usec']-previous['ksmd_cpu_usec'])/1e6/elapsed*100 if elapsed>0 else 0
        rows.append(row)
    return rows


def isolation_plan(workload,noisy=1,*,noise_steps=None):
    if noisy not in (0,1,2):raise ValueError('isolation uses 0, 1 or 2 noisy siblings among eight')
    if not 0<workload['setup_checkpoint_step']<len(workload['steps']):raise ValueError('isolation requires an explicit shared setup prefix')
    if noisy and not noise_steps:raise ValueError('explicit bounded write/compile pressure steps required')
    split=workload['setup_checkpoint_step'];steps=workload['steps']
    return dict(mode='setup-prefix-grpo',group_size=8,
                branch_steps=[steps[:split]+noise_steps if i<noisy else steps for i in range(8)],noisy_siblings=noisy)


def isolation_summary(result,noisy):
    normal=[t['result']['tool_wall_ns']/1e9 for t in result.get('tools',[])
            if t.get('lane','').startswith('branch-') and int(t['lane'].split('-')[-1])>=noisy and 'tool_wall_ns' in t['result']]
    values=sorted(normal)
    return dict(noisy_siblings=noisy,normal_siblings=8-noisy,latency_seconds=statistics_of(values),
                cdf=[dict(latency_s=v,probability=(i+1)/len(values)) for i,v in enumerate(values)],
                status='PASS' if result['status']=='PASS' and values else 'FAIL')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite',choices=('sensitivity','ksm','isolation'),required=True)
    parser.add_argument('--workload',required=True);parser.add_argument('--target',type=Path,required=True)
    parser.add_argument('--inputs',type=Path);parser.add_argument('--assets',type=Path);parser.add_argument('--noise-plan',type=Path)
    parser.add_argument('--profile',type=Path,help='passing admission profile for an incremental workload')
    parser.add_argument('--rounds',type=int,default=3);parser.add_argument('--think-time',default='fixed:4')
    parser.add_argument('--parameters',help='comma-separated sensitivity axes; default all four')
    parser.add_argument('--values',help='comma-separated existing values for one selected sensitivity axis')
    parser.add_argument('--group-size',type=int,default=8)
    parser.add_argument('--output',type=Path,required=True);parser.add_argument('--resume',action='store_true');parser.add_argument('--retry-failed',action='store_true')
    add_monitor_argument(parser);args=parser.parse_args(argv)
    spec=load_registry()[args.workload];workload=prepare_admitted(spec,dict(inputs=args.inputs,assets=args.assets,profile=args.profile))
    target=json.loads(args.target.read_text());options=dict(think_time=args.think_time,monitor_profile=args.monitor_profile)
    if args.group_size<1:parser.error('--group-size must be positive')
    if args.values and args.suite!='sensitivity':parser.error('--values requires --suite sensitivity')
    if args.suite=='sensitivity':cases=sensitivity_cases(args.workload,args.rounds,parameters=args.parameters.split(',') if args.parameters else None,
        values=[json.loads(v) for v in args.values.split(',')] if args.values else None,**options)
    elif args.suite=='ksm':cases=convergence_cases(args.workload,**options)
    else:
        if not args.noise_plan:parser.error('isolation requires a bounded --noise-plan')
        cases=[dict(backend='idax-full',workload=args.workload,workloads=[args.workload],rollout='isolation',
                    case_id=f'{r}-{n}',round=r,noisy_siblings=n,**options) for r in range(1,args.rounds+1) for n in ((0,1,2) if r%2 else (2,1,0))]
    async def runner(case,directory):
        plan=default_plan('setup-prefix-grpo',[workload],group_size=args.group_size)
        if args.suite=='ksm':plan.update(retire_on_finish=False,convergence_seconds=120)
        if args.suite=='isolation':plan=isolation_plan(workload,case['noisy_siblings'],noise_steps=json.loads(args.noise_plan.read_text()))
        result=await run_case(case,workload,plan,target,directory)
        result['experiment']=args.suite
        if args.suite=='isolation':result['isolation']=isolation_summary(result,case['noisy_siblings'])
        if args.suite=='sensitivity':result.update(parameter=case['parameter'],parameter_value=case['parameter_value'])
        write_json(directory/'result.json',result);return result
    result=asyncio.run(execute_matrix(cases,args.output,runner,context=dict(target=target,workload=spec,options=options,
        input_digest=workload.get('input_digest'),group_size=args.group_size,
        noise_plan=json.loads(args.noise_plan.read_text()) if args.noise_plan else None),
        resume=args.resume,retry_failed=args.retry_failed))
    print('status='+result['status']);return 0 if result['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
