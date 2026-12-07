#!/usr/bin/env python3
"""Export capture sub-stages and reproducible, compact workload summaries."""
import argparse
import csv
import json
from pathlib import Path
import statistics

EXPERIMENT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories',type=Path,nargs='+')
    args=parser.parse_args();rows=[];summaries=[]
    for directory in args.directories:
        report=json.loads((directory/'p4-lab.json').read_text())
        for run in report['runs']:
            identity=dict(task=report.get('task',''),cell=directory.name,round=run['round'],variant=run.get('variant',run['mode']),report_passed=report['passed'])
            summary={**identity,'report_passed':report['passed'],**{k:run.get(k) for k in ('passed','fork_ns','snapshot_ns',
                'physical_union_bytes','file_cache_union_bytes','cgroup_memory_peak_bytes','tool_cpu_seconds',
                'cleanup','cgroup_removed','settings','raw_directory')}}
            summary['captures']=run['capture_timings'];summaries.append(summary)
            summary['body_direct_io_verified']=bool(run['observations']) and all(
                o['body_io_fds'] and all(fd['direct'] for fd in o['body_io_fds']) for o in run['observations'])
            for capture in run['capture_timings']:
                row={**identity,'operation':capture['operation']}
                for key in ('prepare_ns','save_ns','capture_ns'):row[key]=capture[key]
                for key,value in capture.get('idax',{}).items():
                    if isinstance(value,(int,float,bool)):row[key]=value
                before=capture.get('idax',{}).get('native_before_freeze',{})
                after=capture.get('idax',{}).get('native_after_freeze',{})
                for key in before:
                    if isinstance(before[key],(int,float)) and key in after:row['freeze_native_'+key]=after[key]-before[key]
                rows.append(row)
    fields=list(dict.fromkeys(key for row in rows for key in row))
    with (EXPERIMENT/'phase1-captures.csv').open('w') as output:
        writer=csv.DictWriter(output,fields);writer.writeheader();writer.writerows(rows)
    (EXPERIMENT/'phase1-summary.json').write_text(json.dumps(summaries,indent=2)+'\n')
    groups={}
    for row in rows:groups.setdefault((row['task'],row['cell'],row['variant'],row['operation']),[]).append(row)
    for key,values in groups.items():
        fields=('prepare_ns','freeze_ioctl_ns','handoff_ns','prepare_source_rpc_ns','source_ioctl_ns',
                'hints_update_ns','guest_handoff_ioctl_ns','ranges_vsock_ns','bundle_publish_ns')
        print('/'.join(key),{k:round(statistics.median(r[k] for r in values if k in r)/1e6,3)
                            for k in fields if any(k in r for r in values)})
    # The performance record is a static, shareable research figure.
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    early=[(key,values) for key,values in groups.items() if key[3]=='early-fork' and all(v['report_passed'] for v in values)]
    fig,ax=plt.subplots(figsize=(max(7,len(early)*1.5),4.5))
    bottom=[0.0]*len(early)
    for field,label in (('freeze_ns','Freeze'),('seal_root_ns','Seal + root'),
                        ('handoff_ns','Handoff'),('report_free_ns','Report free'),('save_ns','RAM save')):
        values=[statistics.median(r.get(field,0) for r in v)/1e6 for _,v in early]
        ax.bar(range(len(early)),values,bottom=bottom,label=label)
        bottom=[a+b for a,b in zip(bottom,values)]
    ax.set_xticks(range(len(early)),[k[0].split('-')[0]+'\n'+k[1].removeprefix('phase1-')+'\n'+k[2] for k,_ in early])
    ax.set_ylabel('Early capture median (ms)');ax.legend(frameon=False,ncols=3)
    ax.spines[['top','right']].set_visible(False);fig.tight_layout()
    fig.savefig(EXPERIMENT/'phase1-ablation.svg');plt.close(fig)


if __name__=='__main__':main()
