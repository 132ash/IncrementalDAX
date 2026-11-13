#!/usr/bin/env python3
"""Produce paired CSV, phase breakdown and explicit P3/P4 acceptance checks."""
import argparse
import csv
import json
from pathlib import Path
import statistics

MIB = 1<<20


def save(path,value):
    path.write_text(json.dumps(value,indent=2)+'\n')


def summarize(values):
    return dict(median=statistics.median(values),minimum=min(values),maximum=max(values),samples=values)


def report(path):
    config = json.loads((path/'config.json').read_text())
    if 'stage' not in config:
        rows = [json.loads(p.read_text()) for p in sorted(path.glob('vm-*-native.json'))] + [
            json.loads(p.read_text()) for p in sorted(path.glob('vm-*-overlaybd.json'))]
        stage = 'vm'
    else:
        stage = config['stage']
        rows = json.loads((path/'samples.json').read_text())
    flat = []
    breakdown = []
    for row in rows:
        value = dict(pair=row['pair'],system=row['system'])
        if stage in ('e3','e6'):
            keys = ('first_total_ns','total_ns') if stage=='e3' else ('total_ns','tools_ns','memory')
            value.update({k:row[k] for k in keys})
            for n,c in enumerate(row['checkpoints'],1):
                for k in ('pause_ns','durable_ns','freeze_ns','backend_ns','thaw_guest_ns'):
                    value[f'cp{n}_{k}'] = c[k]
                for k in ('layout_ns','resolve_ns','bind_ns','install_ns'):
                    value[f'cp{n}_{k}'] = c['handoff'].get(k,0)
                if stage=='e3':
                    access = row['second']['elapsed_ns'] if n==1 else row['revisit']['elapsed_ns']
                    value[f'cp{n}_pause_access_ns'] = c['pause_ns']+access
            if stage=='e3':
                value['immediate_fsync_ns'] = row['immediate_fsync']['elapsed_ns']
                for part in ('read_ns','write_ns','revisit_ns','sync_ns'):
                    value[f'first_{part}'] = row['first'][part]
            else:
                breakdown.append(dict(pair=row['pair'],system=row['system'],browse=row['browse'],
                    turns=row['turns'],revisits=row['revisits'],checkpoints=row['checkpoints']))
                record = json.loads((path/f'e6-{row["pair"]}-{row["system"]}-final-memory.json').read_text())
                breakdown[-1]['memory'] = {k:record[k] for k in ('expanded_physical_union_bytes',
                    'process_physical_union_bytes','backing_outside_processes_bytes','qemu_pss_bytes',
                    'backend_pss_bytes','controller_pss_bytes','guest','bindings')}
        elif stage=='e4':
            value.update({k:row[k] for k in ('read','active','sealed','shared_bytes')})
            record = json.loads((path/f'e4-{row["pair"]}-{row["system"]}-sealed-memory.json').read_text())
            value.update(backing_resident_bytes=record['backing_resident_bytes'],
                process_union_bytes=record['process_physical_union_bytes'],
                backing_outside_bytes=record['backing_outside_processes_bytes'],
                auxiliary_union_bytes=record['expanded_physical_union_bytes']-record['observed_physical_union_bytes'],
                backend_controller_pss=record['backend_pss_bytes']+record['controller_pss_bytes'])
            if row['system']=='native':
                value['data_union_bytes'] = record['mapped_backing_union_bytes'] + sum(
                    r['cache']['private_pages']*4096 for r in record['guest'])
                value['descriptor_bytes_max'] = max(r['memmap']['metadata_bytes'] for r in record['guest'])
                value['descriptor_budget_excess_max'] = max(g['memmap']['metadata_bytes']-
                    (.02*sum(b['length'] for b in bindings)+MIB)
                    for g,bindings in zip(record['guest'],record['bindings']))
        elif stage=='e5':
            value.update({f'g{n}_memory':row['memory'][str(n)] for n in (1,2,8,16)})
            value['operation_total_ns'] = sum(g['write']['elapsed_ns']+g['checkpoint']['pause_ns']+
                g['revisit']['elapsed_ns'] for g in row['generations'])
            breakdown.append(dict(pair=row['pair'],system=row['system'],generations=row['generations']))
            for n in (8,16):
                record = json.loads((path/f'e5-{row["pair"]}-{row["system"]}-g{n}-memory.json').read_text())
                breakdown[-1][f'g{n}'] = {k:record[k] for k in ('expanded_physical_union_bytes',
                    'process_physical_union_bytes','backing_outside_processes_bytes','qemu_pss_bytes',
                    'backend_pss_bytes','controller_pss_bytes','guest','bindings')}
                breakdown[-1][f'g{n}']['tasks'] = record.get('tasks')
        elif stage=='vm':
            value.update(save_ns=row['memory']['save_ns'],snapshot_bytes=row['memory']['snapshot_bytes'],
                restore_ns=sum(r['restore_ns']+r['binding_ns'] for r in row['restores']),
                write_sync_ns=sum(r['elapsed_ns'] for r in row['writes']))
            value['continuous_ns'] = value['save_ns']+value['restore_ns']+value['write_sync_ns']
            if 'file_workflow_ns' in row:
                value.update({k:row[k] for k in ('file_workflow_ns','disk_prepare_ns','root_publish_ns')})
                value['restore_setup_ns'] = sum(row['restore_setup_ns'])
                value['restored_access_ns'] = sum(row['restored_access_ns'])
                value['workflow_ns'] = value['continuous_ns']+sum(value[k] for k in
                    ('file_workflow_ns','disk_prepare_ns','root_publish_ns','restore_setup_ns','restored_access_ns'))
            breakdown.append(row)
        elif stage=='scale':
            for case in row['cases']:
                prefix = f'm{case["bytes"]//MIB}'
                value[prefix+'_write_ns'] = case['write']['elapsed_ns']
                value[prefix+'_revisit_ns'] = case['revisit']['elapsed_ns']
                value[prefix+'_fsync_ns'] = case['immediate_fsync']['elapsed_ns']
                for k in ('pause_ns','durable_ns','freeze_ns','backend_ns','thaw_guest_ns'):
                    value[prefix+'_'+k] = case['checkpoint'][k]
                value[prefix+'_pause_access_ns'] = case['checkpoint']['pause_ns']+case['revisit']['elapsed_ns']
            breakdown.append(row)
        else:
            breakdown.append(row)
        flat.append(value)
    fields = sorted(set().union(*(r.keys() for r in flat))) if flat else ['pair','system']
    with (path/'samples.csv').open('w') as stream:
        writer = csv.DictWriter(stream,fieldnames=fields,lineterminator='\n')
        writer.writeheader()
        writer.writerows(flat)
    comparisons, gates = {}, {}
    pairs = sorted({r['pair'] for r in flat})
    for field in fields:
        if field in ('pair','system'):
            continue
        data = []
        for pair in pairs:
            a = next((r.get(field) for r in flat if r['pair']==pair and r['system']=='native'),None)
            b = next((r.get(field) for r in flat if r['pair']==pair and r['system']=='overlaybd'),None)
            if a is not None and b:
                data.append((a,b))
        if data:
            comparisons[field] = dict(native=summarize([a for a,b in data]),
                overlaybd=summarize([b for a,b in data]),ratio=summarize([a/b for a,b in data]))
            if stage in ('e3','e6') and field in ('first_total_ns','total_ns','tools_ns','memory'):
                limit = 1.0 if field=='memory' else 1.05
                gates[field] = dict(limit=limit,measured=comparisons[field]['ratio']['median'],
                    passed=comparisons[field]['ratio']['median']<=limit)
            if stage in ('e3','e6') and field.startswith('cp') and field.endswith(('pause_ns','durable_ns','pause_access_ns')):
                over = [a-b-max(2_000_000,.1*b) for a,b in data]
                gates[field] = dict(median_excess_ns=statistics.median(over),passed=statistics.median(over)<=0)
    if stage=='e4' and 'sealed' in comparisons:
        gates['deployment'] = dict(limit=.8,measured=comparisons['sealed']['ratio']['median'],
            passed=comparisons['sealed']['ratio']['median']<=.8)
        body = [r['data_union_bytes'] for r in flat if r['system']=='native']
        gates['data'] = dict(limit_bytes=1.1*268*MIB+4*MIB,maximum_bytes=max(body),passed=max(body)<=1.1*268*MIB+4*MIB)
        metadata = max(r['descriptor_budget_excess_max'] for r in flat if r['system']=='native')
        gates['descriptors'] = dict(maximum_excess_bytes=metadata,passed=metadata<=0)
        active = [next(r['active'] for r in flat if r['pair']==p and r['system']=='native')-
            1.05*next(r['active'] for r in flat if r['pair']==p and r['system']=='overlaybd')-4*MIB for p in pairs]
        gates['active_deployment'] = dict(maximum_excess_bytes=max(active),passed=max(active)<=0)
        pss = [(next(r['backend_controller_pss'] for r in flat if r['pair']==p and r['system']=='native')-
            next(r['backend_controller_pss'] for r in flat if r['pair']==p and r['system']=='overlaybd'))/4 for p in pairs]
        gates['fixed_pss_per_vm'] = dict(limit_bytes=4*MIB,maximum_bytes=max(pss),passed=max(pss)<=4*MIB)
    if stage=='e5':
        growth = []
        for pair in pairs:
            a = next(r for r in flat if r['pair']==pair and r['system']=='native')
            b = next(r for r in flat if r['pair']==pair and r['system']=='overlaybd')
            growth.append((a['g16_memory']-b['g16_memory'])-(a['g8_memory']-b['g8_memory']))
        gates['two_vm_growth'] = dict(limit_bytes=2*MIB,**summarize(growth),passed=statistics.median(growth)<=2*MIB)
    save(path/'analysis.json',dict(stage=stage,comparisons=comparisons,gates=gates))
    save(path/'breakdown.json',breakdown or flat)
    print(path.name,json.dumps(gates))


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories',type=Path,nargs='+')
    for directory in parser.parse_args().directories:
        report(directory)
