"""Plan or execute alternating MicroVM matrices; every attempt remains archived."""
import argparse
import asyncio
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from evaluation.rollout.backends import IDAX, MAIN_BACKENDS, add_a_arguments
from evaluation.rollout.matrix import run_campaign, validate_receipt
from evaluation_runtime import run_case, write_json
from monitor_profiles import add_monitor_argument
from rollout_engine import MODES, step_key
from workload_registry import load_registry, prepare_admitted


def percentile(values, q):
    values=sorted(values)
    if not values:return None
    index=(len(values)-1)*q;lo=math.floor(index);hi=math.ceil(index)
    return values[lo]+(values[hi]-values[lo])*(index-lo)


def statistics_of(values):
    values=[float(v) for v in values if v is not None]
    if any(not math.isfinite(v) for v in values):raise ValueError('nonfinite measurement')
    if not values:return dict(n=0,median=None,iqr=None,min=None,max=None,p50=None,p95=None,p99=None)
    return dict(n=len(values),median=statistics.median(values),iqr=percentile(values,.75)-percentile(values,.25),
                min=min(values),max=max(values),p50=percentile(values,.5),p95=percentile(values,.95),p99=percentile(values,.99))


def planned_cases(backends,workloads,rollouts,rounds=3, *, think_time='none',monitor_profile='calibrated'):
    if rounds<1 or not backends or not workloads or not rollouts:raise ValueError('empty matrix or invalid rounds')
    if set(backends) - {IDAX, 'overlaybd-ksm'}:
        raise ValueError('Use --campaign for build-bound backends')
    if len(set(backends))!=len(backends) or len(set(workloads))!=len(workloads):raise ValueError('duplicate matrix axis')
    if set(rollouts)-set(MODES):raise ValueError('unknown rollout mode')
    result=[]
    groups=[(mode,[workloads] if mode=='cluster-mix' else [[w] for w in workloads]) for mode in rollouts]
    for round_number in range(1,rounds+1):
        for mode,task_groups in groups:
            for tasks in task_groups:
                for backend in (backends if round_number%2 else list(reversed(backends))):
                    row=dict(backend=backend,workloads=list(tasks),workload=','.join(tasks),rollout=mode,
                             round=round_number,think_time=think_time,monitor_profile=monitor_profile)
                    row['case_id']=hashlib.sha256(json.dumps(row,sort_keys=True).encode()).hexdigest()[:20]
                    result.append(row)
    return result


def summarize_attempts(attempts):
    groups=defaultdict(list)
    for attempt in attempts:
        case=attempt['case'];groups[(case['backend'],case['workload'],case['rollout'],
            case.get('ksm','default'),case.get('parameter',''),str(case.get('parameter_value','')),case.get('noisy_siblings',0))].append(attempt)
    result=[]
    for key,rows in sorted(groups.items()):
        accepted={r['case']['case_id']:r for r in rows if r['status']=='PASS'}
        fields=defaultdict(list)
        for row in accepted.values():
            data=row['result'];elapsed=data.get('elapsed_ns',0)/1e9
            fields['elapsed_s'].append(elapsed)
            fields['rollout_throughput_per_hour'].append(data.get('completed_rollouts',0)*3600/elapsed if elapsed else None)
            fields['host_total_cpu_s'].append(data.get('host_total_cpu',{}).get('usage_usec',0)/1e6 if data.get('host_total_cpu') else None)
            fields['memory_peak_bytes'].append(data.get('memory_peak_bytes'))
            fields['memory_gib_seconds'].append(data.get('memory_gib_seconds'))
            for item in data.get('lifecycle',[]):
                for key_ns in ('commit_ns','restore_request_ns','reconnect_ns','executable_ready_ns'):
                    if item.get(key_ns) is not None:
                        fields[key_ns].append(item[key_ns])
            for name in ('rbytes','wbytes'):
                fields[name].append(data.get('io_delta',{}).get(name))
            fields['tool_wall_s'].append(data.get('timing',{}).get('tool_wall_ns',0)/1e9)
            for field in ('total_host_pfn_bytes','file_cache_pfn_bytes','idax_native_body_pfn_bytes','idax_native_index_pfn_bytes','ram_snapshot_backing_pfn_bytes'):
                values=[r[field] for r in data.get('observations',[]) if r.get(field) is not None]
                fields[field].append(max(values) if values else None)
            fields['tool_latency_s'].extend(t['result']['tool_wall_ns']/1e9 for t in data.get('tools',[]) if t['result'].get('tool_wall_ns') is not None and not t.get('cache_hit') and not t.get('replay_for_restore'))
        metrics={name:statistics_of(values) for name,values in fields.items()}
        if rows[0]['case'].get('campaign_identity'):
            for metric in metrics.values():
                if metric['n']<100:metric['p99']=None
        result.append(dict(backend=key[0],workload=key[1],rollout=key[2],attempts=len(rows),
                           ksm=key[3],parameter=key[4],parameter_value=key[5],noisy_siblings=key[6],
                           failures=sum(r['status']!='PASS' for r in rows),accepted_rounds=len(accepted),
                           metrics=metrics))
    return result


def matrix_fingerprint(cases,context):
    return hashlib.sha256(json.dumps(dict(cases=cases,context=context),sort_keys=True).encode()).hexdigest()


async def execute_matrix(cases,output,runner, *, context=None,resume=False,retry_failed=False,
                         retry_reason=None,stop_on_failure=False):
    output=Path(output);output.mkdir(parents=True,exist_ok=True);state_path=output/'matrix.json'
    fingerprint=matrix_fingerprint(cases,context or {})
    state=dict(version=1,fingerprint=fingerprint,cases=cases,context=context or {},attempts=[],status='RUNNING')
    if state_path.exists():
        if not resume:raise ValueError('matrix exists; use --resume')
        state=json.loads(state_path.read_text())
        if state['fingerprint']!=fingerprint:raise ValueError('resume inputs/settings differ')
        expected={case['case_id']:case for case in cases}
        for attempt in state['attempts']:
            case=attempt['case']
            if expected.get(case['case_id'])!=case:raise ValueError('attempt is from another matrix')
            if attempt['status']!='RUNNING':
                if case.get('campaign_identity'):
                    validate_receipt(case,attempt['result'])
                    if (attempt['status']!=attempt['result']['status'] or
                            not attempt['result'].get('service_cleanup',{}).get('verified')):
                        raise ValueError('invalid status or missing cleanup verification before campaign resume')
                continue
            receipt=output/('attempt-'+str(attempt['attempt']).zfill(4))/'result.json'
            if receipt.exists():
                result=json.loads(receipt.read_text())
                if case.get('campaign_identity'):validate_receipt(case,result)
                if result.get('status') in ('PASS','FAIL') and result.get('service_cleanup',{}).get('verified'):
                    attempt.update(status=result['status'],result=result,recovered_from_result=True)
        interrupted=[a for a in state['attempts'] if a['status']=='RUNNING']
        if interrupted:raise ValueError('interrupted attempt requires recorded cleanup verification before resume')
    completed={a['case']['case_id'] for a in state['attempts'] if a['status']=='PASS'}
    failed={a['case']['case_id'] for a in state['attempts'] if a['status']=='FAIL'}
    for case in cases:
        if case['case_id'] in completed:continue
        if case['case_id'] in failed and not retry_failed:raise ValueError('failed attempt retained; --retry-failed is required to rerun')
        attempt=dict(case=case,status='RUNNING',attempt=len(state['attempts'])+1,started_ns=time.time_ns())
        if case['case_id'] in failed and retry_reason:
            attempt['retry_reason']=retry_reason
        state['attempts'].append(attempt);write_json(state_path,state)
        directory=output/('attempt-'+str(attempt['attempt']).zfill(4));directory.mkdir(exist_ok=False)
        try:
            result=await runner(case,directory)
            if case.get('campaign_identity'):
                try:validate_receipt(case,result)
                except ValueError as exc:result.update(status='FAIL',receipt_error=str(exc))
            attempt.update(status=result['status'],result=result)
        except Exception as exc:attempt.update(status='FAIL',result=dict(status='FAIL',error=repr(exc)))
        attempt['finished_ns']=time.time_ns();state['summary']=summarize_attempts(state['attempts'])
        state['status']='FAIL' if attempt['status']!='PASS' else 'RUNNING';write_json(state_path,state)
        if attempt['status']!='PASS':
            # Keep the failed denominator. Only start another independent v2 case
            # when its predecessor has a verified cleanup receipt.
            if stop_on_failure or not case.get('campaign_identity') or not attempt['result'].get('service_cleanup',{}).get('verified'):
                return state
    passed={a['case']['case_id'] for a in state['attempts'] if a['status']=='PASS'}
    state.update(status='PASS' if len(passed)==len(cases) else 'FAIL',summary=summarize_attempts(state['attempts']))
    write_json(state_path,state)
    return state


def branch_tree(paths):
    """Compress sampled paths at their actual divergence points."""
    nodes=[]
    def build(items,parent=None):
        length=0
        while all(len(p)>length for _,p in items) and len({step_key(p[length]) for _,p in items})==1:length+=1
        name='node-'+str(len(nodes));nodes.append(dict(id=name,parent=parent,steps=items[0][1][:length]))
        groups=defaultdict(list)
        for role,path in items:
            if len(path)>length:groups[step_key(path[length])].append((role,path[length:]))
        for group in groups.values():build(group,name)
    build(list(paths.items()));return nodes


def default_plan(mode,workloads, *, group_size=8):
    workload=workloads[0];steps=workload['steps'];paths=list(workload.get('branches',{}).values())
    plan=dict(mode=mode,group_size=group_size)
    if mode in ('cold-grpo','setup-prefix-grpo'):
        if paths:plan['branch_steps']=paths
    elif mode=='bpo-tree':
        if paths:plan['nodes']=branch_tree(workload['branches'])
        else:
            split=workload['setup_checkpoint_step'] or max(1,len(steps)//2)
            plan['nodes']=[dict(id='prefix',steps=steps[:split])]+[dict(id=f'leaf-{i}',parent='prefix',steps=steps[split:]) for i in range(group_size)]
    elif mode=='online-tvcache':
        plan.update(tcg_max_snapshots=8,trajectories=[dict(steps=p,arrival_ns=i*250000000) for i,p in enumerate(paths or [steps]*group_size)])
    elif mode=='mcts-beam':raise ValueError('mcts-beam requires an explicit recorded scores/generation_steps plan')
    else:
        plan.update(max_groups=len(workloads),groups=[dict(workload=w,arrival_ns=i*250000000,
            plan=default_plan('setup-prefix-grpo' if 0<w['setup_checkpoint_step']<len(w['steps']) else 'cold-grpo',[w],group_size=group_size)) for i,w in enumerate(workloads)])
    return plan


def build_parser():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backends')
    add_a_arguments(parser)
    frozen=parser.add_mutually_exclusive_group()
    frozen.add_argument('--campaign',type=Path,help='sealed v2 campaign.json')
    frozen.add_argument('--cluster-mix',type=Path,help='ordered table of frozen v2 groups and arrivals')
    parser.add_argument('--wait',help='recorded (default), zero, request-only, scaled:N, fixed:seconds')
    parser.add_argument('--checkpoint-pause-ms', type=int, default=0,
                        help='short pause after each completed campaign snapshot, before dependents run')
    parser.add_argument('--reference',action='store_true',help='replay with verification on A only')
    parser.add_argument('--verify',action=argparse.BooleanOptionalAction,
                        help='execute recorded terminal verifiers (default); --no-verify for timing only')
    parser.add_argument('--memory-cap-gib',type=int)
    parser.add_argument('--seed',type=int,default=0)
    parser.add_argument('--tvcache',action='store_true')
    parser.add_argument('--tvcache-control',type=Path,help='freeze cache decisions from a successful result.json')
    parser.add_argument('--asset-cache',type=Path)
    parser.add_argument('--workloads',help='legacy regression only')
    parser.add_argument('--rollouts',default='cold-grpo');parser.add_argument('--rounds',type=int,default=3)
    parser.add_argument('--think-time',default='fixed:4');add_monitor_argument(parser)
    parser.add_argument('--group-size',type=int,default=8);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--retire-on-finish',action=argparse.BooleanOptionalAction,default=True)
    parser.add_argument('--tcg-max-snapshots',type=int,default=8)
    parser.add_argument('--target',type=Path);parser.add_argument('--inputs-map',type=Path);parser.add_argument('--rollout-plans',type=Path)
    parser.add_argument('--execute',action='store_true');parser.add_argument('--resume',action='store_true');parser.add_argument('--retry-failed',action='store_true')
    parser.set_defaults(rollouts=None,rounds=None,think_time=None,group_size=None,monitor_profile=None)
    return parser


def main(argv=None):
    parser=build_parser();args=parser.parse_args(argv)
    if args.campaign or args.cluster_mix:
        try:return run_campaign(args,execute_matrix,run_case,write_json)
        except (ValueError,KeyError,OSError,RuntimeError) as exc:parser.error(str(exc))
    if not args.workloads or args.reference or args.wait or args.verify is not None or args.tvcache or args.tvcache_control or args.memory_cap_gib:
        parser.error('use --campaign or --cluster-mix for v2, or --workloads for a historical regression')
    if args.a_direct_io or args.a_damon:
        parser.error('A switches require --campaign or --cluster-mix')
    args.backends=args.backends or IDAX
    if MAIN_BACKENDS[0] in args.backends.split(',') or args.monitor_profile=='off':
        parser.error('the upstream backend requires --campaign')
    args.rollouts=args.rollouts or 'cold-grpo'
    args.rounds=3 if args.rounds is None else args.rounds
    args.think_time=args.think_time or 'fixed:4'
    args.group_size=8 if args.group_size is None else args.group_size
    args.monitor_profile=args.monitor_profile or 'calibrated'
    registry=load_registry()
    tasks=args.workloads.split(',') if args.workloads!='tier1' else [k for k,v in registry.items() if v['tier']==1]
    if set(tasks)-registry.keys():parser.error('unknown workload')
    cases=planned_cases(args.backends.split(','),tasks,args.rollouts.split(','),args.rounds,
                        think_time=args.think_time,monitor_profile=args.monitor_profile)
    if not args.execute:
        args.output.mkdir(parents=True,exist_ok=True)
        write_json(args.output/'plan.json',dict(cases=cases,execution='NOT_EXECUTED'));print('planned='+str(len(cases)));return 0
    if not args.target or not args.inputs_map:parser.error('--execute requires --target and --inputs-map')
    target=json.loads(args.target.read_text());inputs=json.loads(args.inputs_map.read_text())
    prepared={task:prepare_admitted(registry[task],inputs.get(task,{})) for task in tasks}
    plans=json.loads(args.rollout_plans.read_text()) if args.rollout_plans else {}
    async def runner(case,directory):
        workloads=[prepared[t] for t in case['workloads']]
        plan=plans.get(case['workload'],{}).get(case['rollout']) or default_plan(case['rollout'],workloads,group_size=args.group_size)
        plan=dict(plan,retire_on_finish=args.retire_on_finish)
        if plan['mode']=='online-tvcache':plan['tcg_max_snapshots']=args.tcg_max_snapshots
        return await run_case(case,workloads[0],plan,target,directory)
    context=dict(target=target,inputs=inputs,plans=plans,group_size=args.group_size,
                 retire_on_finish=args.retire_on_finish,tcg_max_snapshots=args.tcg_max_snapshots,
                 workload_specs={t:registry[t] for t in tasks},input_digests={t:p.get('input_digest',p.get('asset_manifest')) for t,p in prepared.items()})
    from kernel_capabilities import load_kernel_profile
    context['kernel_profile']=load_kernel_profile(target['kernel_profile'])
    result=asyncio.run(execute_matrix(cases,args.output,runner,context=context,resume=args.resume,retry_failed=args.retry_failed))
    print('status='+result['status']);return 0 if result['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
