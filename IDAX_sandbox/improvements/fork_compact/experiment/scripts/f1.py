"""Final same-host, alternating OverlayBD / M1.5 switches / new implementation."""
from phase1 import ROOT, validate_prefix, PrefixUnstable
from common import p4, select_task, run_graph, equivalence, save
from pathlib import Path
import json
import os
import time


def run(task, snapshot_before_late=True):
    identity,graph=select_task(task)
    root=ROOT/'results/runs'/('f1-'+task+'-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime()))
    root.mkdir(parents=True)
    Path('/sys/fs/cgroup/cgroup.subtree_control').write_text('+memory +cpu +pids')
    report=dict(phase='F1' if snapshot_before_late else 'F1-independent-late',task=task,identity=identity,
        passed=False,snapshot_before_late=snapshot_before_late,run=str(root.relative_to(ROOT)),runs=[])
    paths=[]
    try:
        for mode in ('overlaybd','idax'):
            path=root/('warm-'+mode);path.mkdir();p4.warm(mode,path)
        for n in (1,2):
            labels=('overlaybd','m1.5','fork_compact')
            for label in (labels if n==1 else reversed(labels)):
                mode='overlaybd' if label=='overlaybd' else 'idax'
                old=label=='m1.5'
                settings=dict(IDAX_IMAGE_GC='off',IDAX_RAM_ZEROED='on',IDAX_CAPTURE_HANDOFF='on',
                    IDAX_RESTORE_PREFAULT_BYTES='131072',IDAX_VSOCK_RECONNECT='fast',
                    IDAX_PRE_FREEZE_SYNC='off',IDAX_NATIVE_QUEUES='1')
                for switch in ('IDAX_GUEST_REPLY_BATCH','IDAX_HANDOFF_BATCH','IDAX_BUNDLE_BATCH_SYNC',
                               'IDAX_BROKER_READY_POLL','IDAX_RETIRED_BINDINGS','IDAX_NATIVE_GC','IDAX_BINDING_DRAIN'):
                    settings[switch]='off' if old else 'on'
                settings['IDAX_COMPACT_MODE']='off' if old else 'auto'
                os.environ.update(settings)
                print(f'F1_START {task} {n} {label}',flush=True)
                for attempt in range(4):
                    p4.clear_owned_snapshots();os.sync();Path('/proc/sys/vm/drop_caches').write_text('3')
                    path=root/(f'r{n}-{label}'+(f'-retry{attempt}' if attempt else ''));path.mkdir()
                    os.environ['IDAX_NATIVE_GC_TRACE']=str(path/'native-gc.jsonl')
                    try:
                        row=run_graph(mode,n,path,graph,snapshot_before_late=snapshot_before_late,prefix_check=validate_prefix)
                        break
                    except PrefixUnstable:
                        report.setdefault('excluded_prefixes',[]).append(str(path.relative_to(ROOT)))
                        save(root/'result.json',report)
                        if attempt==3:raise
                paths.append(path)
                row.update(variant=label,settings=settings,raw_directory=str(path.relative_to(ROOT)))
                report['runs'].append(row);save(root/'result.json',report)
                print(f'F1_DONE {task} {n} {label}',flush=True)
                print(json.dumps(dict(event='F1-metrics',task=task,round=n,variant=label,
                    early_ms=row['fork_ns'][0]/1e6,late_ms=row['fork_ns'][1]/1e6,
                    snapshot_ms=row.get('snapshot_ns',0)/1e6,pfn_mib=row['physical_union_bytes']/2**20,
                    cache_mib=row['file_cache_union_bytes']/2**20,peak_mib=row['cgroup_memory_peak_bytes']/2**20,
                    tool_cpu_s=row['tool_cpu_seconds'],passed=row['passed'])),flush=True)
        report['equivalence']=equivalence(paths,report['runs'],list(graph))
        report['passed']=all(r['passed'] for r in report['runs'])
    finally:
        save(root/'result.json',report);save(ROOT/'results/p4.json',report)
