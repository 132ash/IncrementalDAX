#!/usr/bin/env python3
"""Rebuild IDAX / OverlayBD tables from retained and paired real-task records."""
import argparse
import csv
import json
from pathlib import Path
import statistics

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT/'performance/data'
OLD = ROOT/'results/performance/20261201-full-sharing-no-regression/formal-v2/t1'
NEW = ROOT/'results/performance/20261202-lightweight-incremental-dax'
FORMAL = ROOT/'results/performance/20261202-agent-comparison'
TASKS = ['prettier-6604', 'sphinx-7590', 'xarray-6992']
STRATEGIES = ['grpo', 'bpo', 'tvcache-parallel']
MIB = 1 << 20


def read(path):
    return json.loads(path.read_text())


def write_csv(name, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with (DATA/name).open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def union_ns(actions):
    total, end = 0, 0
    for a in sorted(actions, key=lambda a: a['start_ns']):
        total += max(0, a['end_ns']-max(end, a['start_ns']))
        end = max(end, a['end_ns'])
    return total


def integral(points, start, end):
    total = covered = 0
    for a, b in zip(points, points[1:]):
        left, right = max(start, a['ns']), min(end, b['ns'])
        if left >= right:
            continue
        slope = (b['current']-a['current'])/(b['ns']-a['ns'])
        va = a['current']+slope*(left-a['ns'])
        vb = a['current']+slope*(right-a['ns'])
        total += (va+vb)/2*(right-left)
        covered += right-left
    assert covered == end-start
    return total/1e9/(1 << 30)


def retained():
    paths = [(p, 'OverlayBD', 'historical') for p in sorted(OLD.glob('*/agent-replay/agent-replay-1-overlaybd.json'))]
    assert len(paths) == 9
    for batch in ['p4-app-b512-v44-fixed', 'p4-app-b512-v44-fixed-reverse', 'p4-app-b512-a3-v44-fixed-reverse']:
        paths += [(p, 'IDAX', 'historical') for p in sorted((NEW/batch).glob('*/agent-replay/agent-replay-1-f2.json'))]
    assert len(paths) == 15
    return paths


def measured(root, origin):
    manifest = root/'suite.json'
    if not manifest.exists():
        return []
    paths = []
    for job in read(manifest)['jobs']:
        if job.get('returncode') != 0:
            continue
        for system in job['order']:
            path = root/job['case']/'agent-replay'/f'agent-replay-1-{system}.json'
            # All repetitions collected before inode-type classification are
            # replaced as a complete set, independently of their performance.
            if origin == 'normal':
                replacement_root = root.with_name('normal-cache')
                replacement_manifest = replacement_root/'suite.json'
                if replacement_manifest.exists() and any(j['case'] == job['case'] and j.get('returncode') == 0
                        for j in read(replacement_manifest)['jobs']):
                    path = replacement_root/job['case']/'agent-replay'/f'agent-replay-1-{system}.json'
            assert path.is_file(), path
            paths.append((path, 'IDAX' if system == 'idax' else 'OverlayBD', origin))
    return paths


def io_delta(before, after):
    return {key:sum(v.get(key, 0) for v in after.get('io', {}).values())-
                sum(v.get(key, 0) for v in before.get('io', {}).values())
            for key in ['rbytes', 'wbytes', 'rios', 'wios']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=FORMAL)
    parser.add_argument('--round3-root', type=Path, default=ROOT/'results/idax-round3')
    args = parser.parse_args()
    paths = retained()+measured(args.root/'normal', 'normal')+measured(args.root/'io', 'io_trace')
    tables = {name:[] for name in ['samples', 'tools', 'checkpoints', 'restores', 'memory', 'page-cache', 'cache-boundaries', 'file-io', 'backend-io']}
    audits, records = [], {}
    for number, (path, system, origin) in enumerate(paths, 1):
        r = read(path)
        from rl_rollout_report import audit as rollout_audit
        rollout_audit(path, r)
        cfg = r['configuration']
        count = len(r['leaves'])
        assert count in (4, 7) and len(r['stopped']) == count
        assert len(r['actions']) == r['expected']['actions']
        assert len(r['segments']) == r['expected']['segments']
        assert cfg['vcpus'] == 2 and cfg['ram_mib'] == 3072
        assert cfg['vcpu_partitions'] == [[2*i, 2*i+1] for i in range(count)]
        assert not cfg['ksm'] and r['cold_body']['resident_bytes'] == 0
        assert all(not a['tool']['timeout'] for a in r['actions'])
        assert all(g['files'] and all(f['direct'] for f in g['files']) for g in r['data_fds'])
        assert len(r['snapshots']) == r['expected']['saves']
        children = [child for group in r['restore_groups'] for child in group['children']]
        assert len(children) == (0 if r['strategy'] == 'grpo' else count-1)
        for suffix, key, expected in [('cleanup','runtime_removed',True), ('catalog-cleanup','open_artifact_fds',[])]:
            value = read(path.with_name(path.stem+'-'+suffix+'.json'))
            assert value[key] == expected and not value.get('errors'), path
        cgroup = read(path.with_name(path.stem+'-cgroup.json'))
        assert not cgroup['procs'].strip()
        events = {k:int(v) for k,v in (line.split() for line in cgroup['events'].splitlines())}
        assert not any(events.get(k, 0) for k in ['oom','oom_kill','high','max'])
        inventory = path.with_name(path.stem+'-implementation')/'inventory.json'
        assert inventory.is_file()
        lab = read(path.parents[1]/'lab.json')
        suite = read(path.parents[2]/'suite.json')['configuration']
        assert lab['ram_mib'] == 24576 and lab['ready']['cpus'] == 24
        if system == 'IDAX':
            assert cfg['min_native_bytes'] == 0
        frequency = 'fixed_2800000_khz' if origin != 'historical' or system == 'IDAX' else 'not_recorded'
        pair = ''
        if origin != 'historical':
            from lightweight_cpu import paired_policy
            paired_policy([path.parents[1]])
            cpu = read(path.parents[1].with_name(path.parents[1].name+'-cpu.json'))
            assert cpu['frequency_khz'] == 2800000
            pair = int(path.parents[1].name.rsplit('-', 1)[1])
            assert bool(cfg['io_trace']) == (origin == 'io_trace')
        identity = dict(sample_id=f's{number:03d}', task=r['task'], strategy=r['strategy'],
                        rollout_count=count, system=system, origin=origin, pair=pair)
        phases = {p['name']:p for p in r['phases']}
        before, after = phases['execution-start'], phases['execution-complete']
        actions, snapshots, memory = r['actions'], r['snapshots'], r['memory']
        points = sorted([json.loads(line) for line in path.with_name(path.stem+'-trend.jsonl').read_text().splitlines()], key=lambda p:p['ns'])
        cache_point = min(points, key=lambda p:abs(p['ns']-r['end_ns']))
        assert memory['partition_sum_bytes'] == memory['expanded_physical_union_bytes']
        mismatches = [dict(role=a['role'], segment=a['segment'], step=a['step'], command=a['command'],
                          expected=a['expected_exit'], actual=a['tool']['exit_code']) for a in actions if not a['expected_exit_matches']]
        restore_values = [c['ready_ns']/1e6 for c in children]
        row = dict(**identity, comparison_basis='same_environment' if origin != 'historical' else 'cross_batch',
            task_wall_ms=(r['end_ns']-r['start_ns'])/1e6,
            tools_sum_ms=sum(a['host_ns'] for a in actions)/1e6,
            tools_busy_union_ms=union_ns(actions)/1e6,
            tools_cpu_sum_ms=sum(a['tool']['user_ns']+a['tool']['system_ns'] for a in actions)/1e6,
            sandbox_cpu_core_s=(after['cpu']['usage_usec']-before['cpu']['usage_usec'])/1e6,
            checkpoint_sum_ms=sum(s['checkpoint_ns'] for s in snapshots)/1e6 if snapshots else '',
            checkpoint_freeze_sum_ms=sum(s['checkpoint']['freeze_ns'] for s in snapshots)/1e6 if snapshots else '',
            checkpoint_backend_sum_ms=sum(s['checkpoint']['backend_ns'] for s in snapshots)/1e6 if snapshots else '',
            checkpoint_handoff_sum_ms=sum(s['checkpoint'].get('handoff', {}).get('fanout', {}).get('elapsed_ns', 0) for s in snapshots)/1e6 if snapshots else '',
            checkpoint_other_sum_ms=sum(s['checkpoint_ns']-s['checkpoint']['freeze_ns']-s['checkpoint']['backend_ns']-
                s['checkpoint'].get('handoff', {}).get('fanout', {}).get('elapsed_ns', 0) for s in snapshots)/1e6 if snapshots else '',
            save_total_sum_ms=sum(s['save_ns'] for s in snapshots)/1e6 if snapshots else '',
            save_pause_sum_ms=sum(s['pause_ns'] for s in snapshots)/1e6 if snapshots else '',
            restore_mean_ms=statistics.mean(restore_values) if children else '',
            restore_max_ms=max(restore_values) if children else '',
            restore_sum_ms=sum(restore_values) if children else '',
            restore_group_sum_ms=sum(g['wall_ns'] for g in r['restore_groups'])/1e6 if children else '',
            restore_groups_union_ms=union_ns(r['restore_groups'])/1e6 if children else '',
            startup_mean_ms=statistics.mean(s['startup_ns'] for s in r['starts'])/1e6,
            checkpoint_count=len(snapshots), restore_count=len(children), created_vms=len(r['stopped']),
            peak_live_vms=count, leaves=count, actions=len(actions), expected_exit_mismatches=len(mismatches),
            raw_path=str(path.relative_to(ROOT)), l1_kernel=lab['ready']['kernel'], cpu_frequency_policy=frequency)
        tables['samples'].append(row)
        tables['memory'].append(dict(**identity, observation='after_tools_before_cleanup',
            pfn_union_mib=memory['expanded_physical_union_bytes']/MIB,
            execution_peak_mib=after['cgroup_peak_bytes']/MIB,
            execution_gib_seconds=integral(points, r['start_ns'], r['end_ns'])))
        guest_cache = []
        for guest in memory['guest']:
            info = {line.split(':')[0]:int(line.split()[1]) for line in guest['meminfo'].splitlines()}
            guest_cache.append((info['Cached']-info['Shmem'])/1024)
        assert len(guest_cache) == count
        ram_files = {(f['device'], f['inode']):f for f in memory['files']+memory.get('extra_files', []) if f['path'].endswith('/ram.state')}
        cache = memory.get('file_cache')
        tables['page-cache'].append(dict(**identity, observation='after_tools_before_cleanup',
            classification=cache.get('classification', 'file_lru') if cache else '',
            guest_file_cache_sum_mib=sum(guest_cache), guest_file_cache_by_observer_order_mib=json.dumps(guest_cache),
            source_body_union_mib=memory['partition_bytes']['source_body']/MIB,
            host_file_cache_mib=cache_point['stat']['file']/MIB, host_shmem_mib=cache_point['stat']['shmem']/MIB,
            host_counter_offset_ms=(cache_point['ns']-r['end_ns'])/1e6,
            ram_snapshot_cache_mib=sum(f['resident_bytes'] for f in ram_files.values())/MIB,
            guest_regular_file_union_mib=cache['guest_file_cache_union_bytes']/MIB if cache and cache.get('classification') == 'regular_file' else '',
            file_data_cache_union_mib=cache['file_data_cache_union_bytes']/MIB if cache else '',
            absent_host_ptes=sum(v['absent_host_ptes'] for v in cache['instances']) if cache else '',
            missing='' if cache else 'historical_sample_without_guest_pfn_census'))
        boundaries = list(r.get('cache_boundaries', []))
        final_cache = path.with_name(path.stem+'-cache-pages.json')
        if final_cache.exists():
            boundaries += [dict(value, boundary='after-all-tools') for value in read(final_cache)]
        for boundary in boundaries:
            guest = boundary['guest']
            info = {line.split(':')[0]:int(line.split()[1]) for line in guest['meminfo'].splitlines()}
            classes = guest.get('file_lru_classes', {})
            tables['cache-boundaries'].append(dict(**identity, boundary=boundary['boundary'],
                slot=boundary['slot'], role=boundary['role'], cut=boundary.get('cut',''),
                host_ns=boundary.get('host_ns',''), guest_cached_minus_shmem_mib=(info['Cached']-info['Shmem'])/1024,
                regular_file_mib=classes.get('regular',0)*4096/MIB if classes else '',
                directory_mib=classes.get('directory',0)*4096/MIB if classes else '',
                block_cache_mib=classes.get('block',0)*4096/MIB if classes else '',
                other_lru_mib=classes.get('other',0)*4096/MIB if classes else '',
                observation_ms=(guest['end_ns']-guest['start_ns'])/1e6))
        for a in actions:
            tool = a['tool']
            key = dict(**identity, role=a['role'], segment=a['segment'], step=a['step'])
            tables['tools'].append(dict(**key, command=a['command'], tool_wall_ms=a['host_ns']/1e6,
                tool_user_ms=tool['user_ns']/1e6, tool_system_ms=tool['system_ns']/1e6,
                tool_cpu_ms=(tool['user_ns']+tool['system_ns'])/1e6,
                minor_faults=tool['minor_faults'], major_faults=tool['major_faults'],
                expected_exit=a['expected_exit'], exit_code=tool['exit_code']))
            io = tool.get('io')
            if origin == 'io_trace':
                from agent_io_reconcile import reconcile
                io = reconcile(path.with_name(tool['io_trace_artifact']), io)
                assert io is not None and io['unfinished_calls'] == 0, (path, key)
                assert io['unclassified_calls'] == 0, (path, key, io.get('unclassified_paths'))
                assert 'backend' in io, (path, key)
            entry = dict(**key, input_blocks=tool['input_blocks'], output_blocks=tool['output_blocks'])
            for field in ['logical_read_bytes','logical_write_bytes','read_calls','write_calls','fsync_calls','fdatasync_calls','transient_file_calls','unclassified_calls','unfinished_calls','failed_calls','excluded_calls','trace_calls','recovered_deleted_calls']:
                entry[field] = io.get(field, '') if io else ''
            for field, source in [('read_syscall_sum_ms','read_ns'),('write_syscall_sum_ms','write_ns'),('fsync_sum_ms','fsync_ns'),('fdatasync_sum_ms','fdatasync_ns')]:
                entry[field] = io[source]/1e6 if io and (not source.startswith(('fsync','fdatasync')) or io[source.replace('_ns','_calls')]) else ''
            for field in ['read_bytes','write_bytes','read_requests','write_requests']:
                entry['guest_block_'+field] = io['guest_block'][field] if io else ''
            for field in ['read_bytes','write_bytes','rchar','wchar','syscr','syscw']:
                entry['backend_'+field] = io.get('backend', {}).get(field, '') if io else ''
            entry.update(status='traced' if io else 'rusage', trace_artifact=tool.get('io_trace_artifact',''))
            tables['file-io'].append(entry)
        for s in snapshots:
            group = next(g for g in r['restore_groups'] if g['snapshot'] == s['name'])
            tables['checkpoints'].append(dict(**identity, cut=s['name'], checkpoint_ms=s['checkpoint_ns']/1e6,
                freeze_ms=s['checkpoint']['freeze_ns']/1e6,
                backend_commit_ms=s['checkpoint']['backend_ns']/1e6,
                handoff_ms=s['checkpoint'].get('handoff', {}).get('fanout', {}).get('elapsed_ns', 0)/1e6,
                other_ms=(s['checkpoint_ns']-s['checkpoint']['freeze_ns']-s['checkpoint']['backend_ns']-
                    s['checkpoint'].get('handoff', {}).get('fanout', {}).get('elapsed_ns', 0))/1e6,
                save_pause_ms=s['pause_ns']/1e6, save_total_ms=s['save_ns']/1e6,
                restore_group_ms=group['wall_ns']/1e6, children=len(group['children'])))
        for group in r['restore_groups']:
            for child in group['children']:
                restore = child['restore']
                tables['restores'].append(dict(**identity, cut=group['snapshot'], role=child['role'], slot=child['slot'],
                    ready_ms=child['ready_ns']/1e6, group_wall_ms=group['wall_ns']/1e6,
                    setup_ms=child['setup_ns']/1e6, backend_setup_ms=child['setup_profile']['backend_ns']/1e6 if 'setup_profile' in child else '',
                    guest_setup_ms=child['setup_profile']['guest_ns']/1e6 if 'setup_profile' in child else '',
                    memory_restore_ms=restore['total_ns']/1e6, ram_load_ms=restore['load_ns']/1e6,
                    prefault_ms=restore.get('prefault_ns',0)/1e6))
        first = min(points, key=lambda p:abs(p['ns']-r['start_ns']))
        last = min(points, key=lambda p:abs(p['ns']-r['end_ns']))
        tables['backend-io'].append(dict(**identity, scope='whole sandbox cgroup; includes startup/save/restore; each L1 device counted once',
            start_offset_ms=(first['ns']-r['start_ns'])/1e6, end_offset_ms=(last['ns']-r['end_ns'])/1e6, **io_delta(first,last)))
        artifacts = {role:read(path.with_name(value['artifact'])) for role,value in r['leaves'].items()}
        audit = dict(**identity, raw_path=row['raw_path'], inventory=str(inventory.relative_to(ROOT)),
            cleanup=True, cold=True, pressure_events=events, exit_mismatches=mismatches,
            fixture=suite['fixture'], input_verification=suite['inputs'])
        records.setdefault((r['task'],r['strategy'],count,origin), []).append((system,r,artifacts,audit,path))
        audits.append(audit)
    comparisons = []
    for key, group in records.items():
        for system,new,new_files,audit,path in group:
            if system != 'IDAX':
                continue
            baseline = next((item for item in group if item[0]=='OverlayBD' and
                             (key[3]=='historical' or item[4].parents[1]==path.parents[1])), None)
            if baseline is None:
                continue
            _,old,old_files,old_audit,_ = baseline
            action_map = lambda r:{(a['role'],a['segment'],a['step']):a for a in r['actions']}
            aa,bb = action_map(old),action_map(new)
            assert aa.keys() == bb.keys()
            assert all(aa[k]['command']==bb[k]['command'] for k in aa)
            assert old_files == new_files, path
            assert old_audit['fixture'] == audit['fixture']
            comparisons.append(dict(task=key[0],strategy=key[1],rollout_count=key[2],origin=key[3],
                baseline=old_audit['sample_id'],candidate=audit['sample_id'],commands_equal=True,
                final_file_bytes_equal=True,fixture_metadata_equal=True,
                exit_differences=[dict(role=k[0],segment=k[1],step=k[2],overlaybd=aa[k]['tool']['exit_code'],
                    idax=bb[k]['tool']['exit_code']) for k in aa if aa[k]['tool']['exit_code']!=bb[k]['tool']['exit_code']]))
    cross_mode = []
    for key, group in records.items():
        if key[3] != 'io_trace':
            continue
        for system, traced, files, audit, path in group:
            reference = next(item for item in records[(*key[:3], 'normal')] if item[0] == system)
            _, normal, normal_files, normal_audit, _ = reference
            commands = lambda r:{(a['role'],a['segment'],a['step']):a['command'] for a in r['actions']}
            assert commands(traced) == commands(normal), path
            assert files == normal_files, path
            cross_mode.append(dict(normal=normal_audit['sample_id'], traced=audit['sample_id'],
                                   commands_equal=True, final_file_bytes_equal=True))
    coverage = []
    for task in TASKS:
        for strategy in STRATEGIES:
            for count in [4,7]:
                group = records.get((task,strategy,count,'normal'),[])
                traced = records.get((task,strategy,count,'io_trace'),[])
                native,baseline = (sum(s==name for s,*_ in group) for name in ['IDAX','OverlayBD'])
                complete = native >= 2 and baseline >= 2
                cache_complete = complete and all(r['memory'].get('file_cache', {}).get('classification') == 'regular_file'
                    and not any(v['absent_host_ptes'] for v in r['memory']['file_cache']['instances'])
                    for _,r,*_ in group)
                io_complete = all(any(s==name for s,*_ in traced) for name in ['IDAX','OverlayBD'])
                coverage.append(dict(task=task,strategy=strategy,rollout_count=count,
                    overlaybd_samples=baseline,idax_samples=native,io_trace_samples=len(traced),
                    status='complete' if complete and cache_complete and io_complete else 'normal_complete' if complete and cache_complete else 'in_progress',
                    tool_time_status='complete' if complete else 'in_progress',
                    checkpoint_status='not_applicable' if strategy=='grpo' else 'complete' if complete else 'in_progress',
                    restore_status='not_applicable' if strategy=='grpo' else 'complete' if complete else 'in_progress',
                    memory_status='complete' if complete else 'in_progress',
                    page_cache_status='complete' if cache_complete else 'in_progress',
                    tool_cpu_status='complete' if complete else 'in_progress',
                    file_io_status='complete' if io_complete else 'in_progress'))
    for name,rows in tables.items():
        write_csv(name+'.csv', rows)
    merged = {row['sample_id']:dict(row) for row in tables['samples'] if row['origin']=='normal'}
    for name in ['memory','page-cache']:
        for row in tables[name]:
            if row['sample_id'] in merged:
                merged[row['sample_id']].update(row)
    summary = []
    metrics = ['tools_sum_ms','tools_cpu_sum_ms','task_wall_ms','checkpoint_sum_ms',
        'save_total_sum_ms','restore_mean_ms','restore_max_ms','restore_group_sum_ms','restore_groups_union_ms',
        'pfn_union_mib','execution_peak_mib','execution_gib_seconds','file_data_cache_union_mib']
    groups = {}
    for row in merged.values():
        key = tuple(row[k] for k in ['rollout_count','task','strategy','system'])
        groups.setdefault(key, []).append(row)
    for key, rows in groups.items():
        for metric in metrics:
            values = [float(row[metric]) for row in rows if row.get(metric) not in ('',None)]
            if values:
                summary.append(dict(zip(['rollout_count','task','strategy','system'],key),metric=metric,
                    n=len(values),median=statistics.median(values),minimum=min(values),maximum=max(values)))
    write_csv('summary.csv',summary)
    write_csv('coverage.csv',coverage)
    audit = dict(date='2026-12-02',rollout_counts=[4,7],samples=audits,comparisons=comparisons,
        cross_mode_checks=cross_mode, normal_samples=sum(x['origin']=='normal' for x in audits),
        traced_samples=sum(x['origin']=='io_trace' for x in audits),historical_samples=15,
        same_environment_pairs=sum(x['origin']=='normal' for x in comparisons))
    audit['replaced_samples'] = [dict(
        original=str(Path(row['raw_path']).as_posix().replace('/normal-cache/','/normal/')),
        replacement=row['raw_path'],reason='ordinary-file inode classification replaced the earlier file-LRU census')
        for row in audits if '/normal-cache/' in row['raw_path']]
    traced_io = [row for row in tables['file-io'] if row['origin'] == 'io_trace']
    audit['trace_validation'] = dict(files=len(traced_io),
        syscalls=sum(row['trace_calls'] for row in traced_io),
        recovered_deleted_calls=sum(row['recovered_deleted_calls'] for row in traced_io),
        all_calls_accounted=True,
        derivation='stored counters plus deleted-file annotations recovered from complete raw traces')
    (DATA/'audit.json').write_text(json.dumps(audit,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(dict(samples=len(paths),tools=len(tables['tools']),cuts=len(tables['checkpoints']),
                          restored_sandboxes=len(tables['restores']),normal_pairs=audit['same_environment_pairs'],
                          completed_cases=sum(x['status']=='complete' for x in coverage))))
    from core_agent_current import update
    update(args.round3_root)


if __name__ == '__main__':
    main()
