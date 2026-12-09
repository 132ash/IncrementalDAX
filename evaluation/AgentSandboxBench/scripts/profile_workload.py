"""Single-sandbox workload admission: unknown measurements never become zeros."""
import argparse
import asyncio
import json
from pathlib import Path

from evaluation_runtime import run_case,write_json
from monitor_profiles import add_monitor_argument
from workload_registry import load_registry,prepare_workload


def profile_result(result):
    observations=result.get('observations',[])
    def peak(field):
        values=[r[field] for r in observations if r.get(field) is not None]
        return max(values) if values else None
    total=peak('total_host_pfn_bytes');file_cache=peak('file_cache_pfn_bytes')
    anon=result.get('anon_peak_bytes')
    setup=[r['result']['validation'] for r in result.get('tools',[]) if r['result'].get('validation',{}).get('setup_complete')]
    rereads=[r['result']['validation'] for r in result.get('tools',[]) if 'runtime_reread_bytes' in r['result'].get('validation',{})]
    written=sum(r['runtime_written_bytes'] for r in setup) if setup else None
    reread=sum(r['runtime_reread_bytes'] for r in rereads) if rereads else None
    errors=[]
    if result.get('status')!='PASS':errors.append('workload_or_cleanup_failed')
    if total is None or file_cache is None or anon is None:errors.append('incomplete_physical_profile')
    if written is None or reread is None:errors.append('missing_runtime_write_reread_evidence')
    elif written<=0 or reread<=0:errors.append('runtime_hotset_not_observed')
    return dict(status='FAIL' if errors else 'PASS',errors=errors,total_host_pfn_bytes=total,
                file_cache_pfn_bytes=file_cache,anon_cgroup_fraction=anon/result['memory_peak_bytes'] if anon is not None and result.get('memory_peak_bytes') else None,
                runtime_written_bytes=written,runtime_written_then_reread_bytes=reread,
                reread_scope='logical read-family traffic to setup-created hot paths, including repeated/validation reads; mmap faults excluded',
                exit_codes=[r['result'].get('exit_code') for r in result.get('tools',[])],
                exit_code_consistent=result.get('status')=='PASS',
                scope='single sandbox; cgroup anon fraction is separate from PFN union; no admission on missing evidence')


def require_profile(path, spec, input_digest=None):
    value=json.loads(Path(path).read_text())
    if value.get('task_id')!=spec['task_id'] or value.get('image')!=spec['image'] or value.get('memory_mib')!=spec['memory_mib']:
        raise ValueError('profiling task/image/memory differs from matrix')
    if value.get('status')!='PASS':raise ValueError('workload profiling admission gate failed')
    if input_digest is not None and value.get('input_digest')!=input_digest:raise ValueError('profile asset/input digest differs')
    return value


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workload',required=True);parser.add_argument('--target',type=Path,required=True)
    parser.add_argument('--inputs',type=Path);parser.add_argument('--assets',type=Path)
    parser.add_argument('--backend',default='idax-full');parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--think-time',default='none');add_monitor_argument(parser)
    parser.add_argument('--strace',type=Path,help='optional local static strace binary for the guest')
    args=parser.parse_args(argv);spec=load_registry()[args.workload]
    workload=prepare_workload(spec,inputs=args.inputs,assets=args.assets)
    if args.monitor_profile=='light':parser.error('profiling requires calibrated or audit PFN observations')
    for step in workload['steps']:step['env']=dict(step.get('env',{}),ASB_PROFILE_IO='1')
    if args.strace:
        workload['uploads'].append(dict(source=str(args.strace.resolve()),destination='/opt/asb-input/strace'))
        workload['bootstrap']=['chmod 755 /opt/asb-input/strace']
    args.output.mkdir(parents=True,exist_ok=False)
    # Keep one VM alive through all_done, so profiling can observe its final hot set.
    plan=dict(mode='cold-grpo',group_size=1,retire_on_finish=False)
    result=asyncio.run(run_case(dict(backend=args.backend,think_time=args.think_time,monitor_profile=args.monitor_profile),
                     workload,plan,json.loads(args.target.read_text()),args.output/'run'))
    profile=dict(profile_result(result),task_id=spec['task_id'],image=spec['image'],memory_mib=spec['memory_mib'],input_digest=workload.get('input_digest'))
    write_json(args.output/'profile.json',profile);print('status='+profile['status']);return 0 if profile['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
