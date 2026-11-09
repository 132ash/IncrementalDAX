#!/usr/bin/env python3
"""Build the evidence index from successful, independently verified experiments."""
import argparse
from collections import Counter, defaultdict
import json
import re
from pathlib import Path
from statistics import median
from write_report import read_samples, summarize

ROOT = Path(__file__).resolve().parents[2]


def numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def flatten(value, prefix=''):
    result = {}
    for key, item in value.items():
        name = prefix + key
        if numeric(item):
            result[name] = item
        elif isinstance(item, dict):
            result.update(flatten(item, name + '_'))
    return result


def groups(rows, fields):
    grouped = defaultdict(list)
    for row in rows:
        grouped['/'.join(str(row.get(f, 'none')) for f in fields)].append(row)
    result = {}
    for key, samples in sorted(grouped.items()):
        columns = defaultdict(list)
        for row in samples:
            for name, value in row['values'].items():
                if numeric(value):
                    columns[name].append(value)
        result[key] = dict(samples=[s['name'] for s in samples], values={
            name: dict(median=median(values), minimum=min(values), maximum=max(values), count=len(values))
            for name, values in sorted(columns.items())})
    return result


def delta(before, after):
    return {key: value-before[key] for key, value in after.items()
            if key in before and numeric(value) and numeric(before[key])}


def profile_summary(profile, symbols):
    categories, leaves, inclusive = Counter(), Counter(), Counter()
    for stack in profile['stacks']:
        names = [re.sub(r'\.(?:isra|constprop|part)\.\d+$', '',
                        symbols.get(ip, {}).get('symbol', 'unresolved')) for ip in stack['ips']]
        count = stack['count']
        leaves[names[0]] += count
        inclusive.update({name: count for name in set(names)})
        if any(n in names for n in ('replace_file_pages', 'mapping_replace_file_page_from', 'file_page_replace_begin')):
            group = 'pte_maintenance'
        elif any(n in names for n in ('update_locked_source', 'cached_first_write')):
            group = 'private_fill_publish'
        elif any('copy_' in n or n in ('memcpy', 'memset') for n in names[:1]):
            group = 'copy_leaf'
        elif any('lock' in n for n in names[:1]):
            group = 'lock_leaf'
        else:
            group = 'other'
        categories[group] += count
    assert not profile.get('lost', 0) and not profile.get('overflow', 0)
    return dict(samples=sum(categories.values()), categories=dict(categories),
        leaves=dict(leaves.most_common(30)), inclusive=dict(inclusive.most_common(40)),
        lost=profile.get('lost', 0), overflow=profile.get('overflow', 0))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, required=True)
    parser.add_argument('--output', type=Path, default=ROOT / 'performance/evidence/current.json')
    args = parser.parse_args()
    root = args.results.resolve()
    raw_root = Path('results') / root.name
    def source_path(path):
        return str(raw_root / Path(path).relative_to(root))
    writes = []
    for name in ('write', 'supplement'):
        if (root / name / 'commands.json').exists():
            writes.extend(row for row in read_samples(root / name) if row['suite'] == 'checkpoint')
    for row in writes:
        row['source'] = source_path(row['source'])
    result = summarize(writes)
    result.update(schema_version=2, measurement_date='2026-11-09',
        raw_record_root=str(raw_root),
        source_revision=json.loads((root / 'environment/host.json').read_text())['source_revision'],
        environment=json.loads((root / 'environment/host.json').read_text()),
        io_samples=[], checkpoint_samples=[], memory_samples=[], preparation_samples=[], diagnostics=[], failures=[],
        excluded_cold=[], excluded_mixed=[], excluded_replaced_io=[])
    records_path = root / 'supplement/commands.json'
    records = json.loads(records_path.read_text()) if records_path.exists() else []
    latest = {r['name']: r for r in records}
    result['recorded_attempts'] = len(records)
    result['planned_samples'] = len(json.loads((root / 'supplement/plan.json').read_text()))
    for record in latest.values():
        if record['exit_code']:
            result['failures'].append({k: record[k] for k in ('name', 'command', 'exit_code')})
            continue
        destination = root / 'supplement' / record['name']
        candidates = [(p, json.loads(p.read_text())) for p in destination.glob('*.json')]
        candidates = [(p, r) for p, r in candidates if r.get('result') == 'PASS' and 'systems' in r]
        assert len(candidates) == 1
        path, sample = candidates[0]
        source = source_path(path)
        base = dict(name=record['name'], source=source, repeat=record.get('repeat'),
                    system=record.get('system'), kind=record.get('kind'), layout=record.get('layout'))
        if record['suite'] in ('memory', 'preparation'):
            target = result['memory_samples' if record['suite'] == 'memory' else 'preparation_samples']
            for system, stages in sample['systems'].items():
                for stage in stages:
                    values = {k: v for k, v in stage.items() if numeric(v)}
                    for key in ('guest_metadata_bytes',):
                        if all(numeric(v) for v in stage.get(key, [])):
                            values[key] = sum(stage.get(key, []))
                    for key in ('transition', 'preparation'):
                        for field in set().union(*(flatten(s or {}) for s in stage.get(key, []))):
                            values[key+'_'+field] = sum(flatten(s or {}).get(field, 0) for s in stage[key])
                    values.update({'host_preparation_'+k: v for k, v in flatten(stage.get('host_preparation', {})).items()})
                    values.update({'host_reclaim_'+k: v for k, v in flatten(stage.get('host_reclaim', {})).items()})
                    if reclaim := stage.get('host_reclaim'):
                        values.update({'host_reclaim_delta_'+k: v for k,v in delta(
                            flatten(reclaim['before']), flatten(reclaim['after'])).items()})
                    batches = stage.get('host_preparation', {}).get('batches', [])
                    if batches:
                        values['prepared_huge_bytes'] = sum(b.get('huge-bytes', b.get('huge_bytes', 0)) for b in batches)
                        values['preparation_huge_errors'] = sum(b.get('huge-errors', b.get('huge_errors', 0)) for b in batches)
                    values['pool_binding_refs'] = sum(b.get('refs', 0) for vm in stage.get('bindings', []) for b in vm if b.get('pool'))
                    target.append(base | dict(system='overlaybd' if system == 'agentenv' else system,
                        stage=stage['stage'], vms=stage['vm_count'], prepare_percent=sample.get('prepare_percent'),
                        consume_percent=sample.get('consume_percent'), release_action=sample.get('release_action'), values=values))
            continue
        run = sample['systems'][0]
        if record['suite'] == 'diagnostic':
            diagnostic = dict(base, variant=record.get('variant'), size=record.get('size', 4096),
                              diagnostic=record['diagnostic'])
            write = run['rounds'][0].get('write_diagnostic')
            if write:
                diagnostic.update({k: write[k] for k in ('elapsed_ms', 'thread_cpu_ms', 'usage', 'transition_delta',
                    'mechanism_calls', 'application_tracepoint_counts', 'syscalls') if k in write})
                if 'profile' in write:
                    diagnostic['profile'] = profile_summary(write['profile'], write['symbols']['symbols'])
                if 'allocation_trace' in write:
                    trace = write['allocation_trace']
                    header = re.search(r'entries-in-buffer/entries-written: (\d+)/(\d+)', trace)
                    assert header and header[1] == header[2]
                    blocks = re.findall(r'(kmalloc|kmem_cache_alloc|mm_page_alloc): ([^\n]+)\n[^\n]*<stack trace>\n((?: => [^\n]+\n)+)', trace)
                    assert len(blocks)*2 == int(header[1])
                    diagnostic['allocation_events'] = len(blocks)
                    diagnostic['conversion_allocations'] = sum(any(n in stack for n in
                        ('cached_first_write', 'update_locked_source', 'dax_idax_transition', 'idax_track_prepared')) for _, _, stack in blocks)
            symbols = next((s['symbols'] for s in run.get('access', []) if s['test'] == 'profile_symbols'), {})
            diagnostic['access_profiles'] = [dict(workload=s['workload'], threads=s['threads'], io_bytes=s['io_bytes'],
                **profile_summary(s, symbols)) for s in run.get('access', []) if s['test'] == 'profile_stacks']
            diagnostic['access_counters'] = [s for s in run.get('access', []) if s['test'] == 'profile_counter']
            diagnostic['access_measurements'] = [s for s in run.get('access', []) if 'mib_s' in s]
            result['diagnostics'].append(diagnostic)
            continue
        if record['suite'] in ('io', 'sync'):
            beginning = None
            observations = {}
            writeback_before = None
            writeback_values = {}
            for row in run.get('access', []):
                if row['test'] == 'writeback_stages':
                    if row['stage'] == 'before':
                        writeback_before = row
                    else:
                        assert writeback_before
                        writeback_values = {'writeback_'+k: v for k, v in delta(flatten(writeback_before), flatten(row)).items()}
                        for source, before, after in zip(('background', 'fsync', 'pressure', 'checkpoint'), writeback_before['sources'], row['sources']):
                            writeback_values.update({'writeback_'+source+'_'+k: v for k, v in delta(before, after).items()})
                    continue
                if row['test'] == 'host_observation':
                    if row['phase'] == 'begin':
                        beginning = row
                    else:
                        assert beginning and beginning['workload'] == row['workload']
                        observations = {'host_interval_ms': (row['host_monotonic_ns']-beginning['host_monotonic_ns'])/1e6}
                        observations.update({'kvm_'+k: v for k, v in delta(beginning['kvm'], row['kvm']).items()})
                        for role, end in row['processes'].items():
                            observations.update({role+'_'+k: v for k, v in delta(beginning['processes'].get(role, {}), end).items()
                                                 if k not in ('rss_bytes', 'threads', 'swap_bytes')})
                        if 'service' in row:
                            observations.update({'service_'+k: v for k, v in delta(flatten(beginning['service']), flatten(row['service'])).items()})
                        if 'backing_cache' in row:
                            observations['cache_identity_verified'] = bool(row.get('backing_cache_inode_deduplicated'))
                            observations['host_resident_pages_before'] = sum(p['resident_pages'] for p in beginning['backing_cache'])
                            observations['host_resident_pages_after'] = sum(p['resident_pages'] for p in row['backing_cache'])
                    continue
                if 'mib_s' in row and row['test'] not in ('profile_counter',):
                    if row['test'].startswith('mixed_') and row.get('latency_sampling_version',0) < 2:
                        result['excluded_mixed'].append(dict(source=source, workload=row['test'], threads=row['threads'],
                            reason='early alternating workload latency sampling selected write parity only'))
                        observations = {}
                        writeback_values = {}
                        continue
                    if row['test'] == 'stream_read' and not observations.get('cache_identity_verified'):
                        result['excluded_cold'].append(dict(source=source, reason='host hard-link cache identity was not recorded', pass_number=row['pass']))
                        observations = {}
                        continue
                    values = flatten(row) | observations | writeback_values
                    if 'user_seconds' in row:
                        values['application_cpu_ms'] = (row['user_seconds']+row['sys_seconds'])*1000
                    if 'p50_us' in row:
                        assert row['p50_us'] <= row['p95_us'] <= row['p99_us']
                    if row['test'] == 'concurrent_fsync':
                        assert row['fsync_calls'] == 128 and row['bytes'] == 512 << 20
                    if row['test'] == 'mixed_50_50_4k':
                        assert row['read_operations'] == row['write_operations']
                    result['io_samples'].append(base | dict(workload=row['test'], threads=row.get('threads', 1),
                        io_bytes=row.get('io_bytes', 65536), layout=record.get('layout', 'same'),
                        pass_number=row.get('pass'), values=values))
                    observations = {}
                    writeback_values = {}
        if record['suite'] == 'checkpoint':
            assert run['result'] == 'PASS' and len(run['rounds']) == 2
            for row in run['rounds']:
                values = flatten({k: v for k, v in row.items() if k not in ('service_status', 'save_detail')})
                values['pause_guest_work_ms'] = sum(row.get(k, 0) for k in
                    ('prepare_ms','dump_ms','detach_ms','receipts_ms','install_ms','thaw_ms'))
                host_names = (('restack_rpc','durability_supplement') if record['system'] == 'overlaybd' else
                    ('memory_tail','memory_index','seal_pool','memory_ranges','memory_publish') if record['completion'] == 'memory' else
                    ('begin','commit','stage_finalize','tail_prepare','activate_next','seal_pool'))
                values['pause_host_work_ms'] = sum(row.get('host_ms', {}).get(k, 0) for k in host_names)
                values['pause_protocol_and_uninstrumented_ms'] = row['pause_wall_ms']-values['pause_guest_work_ms']-values['pause_host_work_ms']
                values['post_resume_maintenance_ms'] = sum(row.get('host_ms', {}).get(k, 0) for k in
                    ('release_writeback_cache','export_delta','runtime_update'))
                before_service = row.get('service_before_resume', {}).get('requests', {})
                after_service = row.get('service_after_resume', {}).get('requests', {})
                if 'dependency_wait_ns' in after_service:
                    values['next_generation_dependency_wait_ms'] = (after_service['dependency_wait_ns']-before_service['dependency_wait_ns'])/1e6
                values['pre_sync_and_stage_ms'] = row.get('fsync_ms', 0)+row.get('stage_wait_ms', 0)
                values['write_to_durable_total_ms'] = row['write_ms']+row.get('write_end_to_durable_ack_ms', 0)
                result['checkpoint_samples'].append(base | dict(completion=record['completion'], generation=row['generation'], values=values))
    # A paired cold-only recheck replaces its earlier stream rows, retaining the
    # independent hot rows and recording why the early cold evidence was excluded.
    unique_io = {}
    for row in result['io_samples']:
        key = tuple(row.get(k) for k in ('repeat', 'system', 'layout', 'workload', 'io_bytes', 'threads', 'pass_number'))
        if key in unique_io:
            assert '-recheck-' in row['name'], key
            result['excluded_replaced_io'].append(dict(source=unique_io[key]['source'],
                workload=row['workload'], threads=row['threads'], replacement=row['source'],
                reason='paired full workload recheck uses the corrected latency-sampling harness'))
        unique_io[key] = row
    result['io_samples'] = list(unique_io.values())
    result['io_groups'] = groups(result['io_samples'], ('system', 'layout', 'workload', 'io_bytes', 'threads', 'pass_number'))
    result['checkpoint_groups'] = groups(result['checkpoint_samples'], ('system', 'kind', 'completion', 'generation'))
    result['memory_groups'] = groups(result['memory_samples'], ('system', 'vms', 'stage'))
    result['preparation_groups'] = groups(result['preparation_samples'], ('prepare_percent', 'consume_percent', 'release_action', 'stage'))
    scope = root / 'scope.json'
    if scope.exists():
        result['scope'] = json.loads(scope.read_text())
    publisher = root / 'publisher-memory/summary.json'
    if publisher.exists():
        result['publisher_memory'] = json.loads(publisher.read_text())
    accounting = root / 'io-accounting/summary.json'
    if accounting.exists():
        result['io_accounting'] = json.loads(accounting.read_text())
    pressure = root/'host-pressure-pilot/0-prepare-release-host-pressure/summary.json'
    if pressure.exists():
        pilot = json.loads(pressure.read_text())
        result['host_pressure_pilot'] = dict(result=pilot['result'], source=source_path(pressure),
            observations=[{k:row[k] for k in ('stage','pool_resident_bytes','host_reclaim') if k in row}
                          for row in pilot['systems']['idax']])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True)+'\n')
    print({k: len(result[k]) for k in ('samples', 'io_samples', 'checkpoint_samples', 'memory_samples', 'preparation_samples', 'diagnostics', 'failures')})


if __name__ == '__main__':
    main()
