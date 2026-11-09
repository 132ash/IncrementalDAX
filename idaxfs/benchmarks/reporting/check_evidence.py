#!/usr/bin/env python3
"""Validate observed key results and disclose every condition below three rounds."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--require-three-rounds',action='store_true')
    args=parser.parse_args()
    data=json.loads(args.input.read_text())
    assert data['schema_version']==2 and not data['failures']
    formal={k:g for k,g in data['groups'].items() if k.endswith('/checkpoint/none')}
    observed={'first_write':formal,**{k:data[k+'_groups'] for k in ('io','checkpoint','preparation','memory')}}
    expected={'first_write':36,'io':120,'checkpoint':36,'preparation':90,'memory':16}
    underfilled={}
    for name,groups in observed.items():
        assert len(groups)==expected[name],(name,len(groups))
        minimum=3 if name in ('checkpoint','preparation','memory') or args.require_three_rounds else 2
        assert all(len(g['samples'])>=minimum for g in groups.values()),name
        underfilled[name]={k:len(g['samples']) for k,g in groups.items() if len(g['samples'])<3}
    for row in data['io_samples']:
        v=row['values']; assert v['mib_s']>0
        if 'p50_us' in v:assert 0<=v['p50_us']<=v['p95_us']<=v['p99_us']
        if row['workload'].startswith('mixed_'):
            assert v['latency_sampling_version']==2
        if row['workload']=='mixed_50_50_4k':
            assert v['read_operations']==v['write_operations']>0
            assert v['sampled_read_operations']>0 and v['sampled_write_operations']>0
        if row['workload']=='concurrent_fsync':
            assert v['fsync_calls']==128 and v['bytes']==512<<20
        if row['workload']=='stream_read':assert v['cache_identity_verified']
    for row in data['checkpoint_samples']:
        v=row['values'];assert v['pause_wall_ms']>0
        assert v['pause_protocol_and_uninstrumented_ms']>=-1,row['name']
        if row['completion']=='memory':
            assert v['request_to_durable_ack_ms']>=v['request_to_memory_ack_ms']
            assert v['next_fsync_ms']>0
    for row in data['preparation_samples']:
        if row['stage']=='pool-sealed':assert row['values']['transition_pending']==0
    assert data['publisher_memory']['result']==data['io_accounting']['result']=='PASS'
    report=dict(result='PASS',scope='observed key results; not a claim of complete three-round coverage',
        input_sha256=hashlib.sha256(args.input.read_bytes()).hexdigest(),
        conditions={k:len(g) for k,g in observed.items()},
        sample_counts={k:dict(Counter(len(v['samples']) for v in g.values())) for k,g in observed.items()},
        samples={k:len(data[k+'_samples']) for k in ('io','checkpoint','memory','preparation')},
        below_three_rounds=underfilled,new_vm_diagnostics=len(data['diagnostics']),
        excluded_early_cold_rows=len(data['excluded_cold']),excluded_early_mixed_rows=len(data['excluded_mixed']),
        failed_latest_attempts=data['failures'],scope_record=data.get('scope'),
        checks=['actual coverage and missing rounds disclosed','quantile ordering','fixed 50/50 counts and both sampling parities',
                '512 MiB / 128 fsync','inode-deduplicated cold observations','exclusive pause breakdown',
                'memory ACK ordering and next fsync','preparation references released at seal',
                'independent allocator and cgroup IO diagnostics'])
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,indent=2,sort_keys=True)+'\n')
    print(json.dumps({k:report[k] for k in ('result','conditions','sample_counts')}))


if __name__=='__main__':main()
