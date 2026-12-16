"""Audit independent receipts before recomputing whole-graph and per-cut comparisons."""
from pathlib import Path

from evaluation.ablation.audit import _audit_monitor
from evaluation.branching.audit import audit_run, _decisions
from evaluation.branching.graphs import as_csv, read
from evaluation.rollout.events import check, identity
from evaluation.rollout.replay import physical_events
from evaluation.rollout.vm.damon import boot_args, _params
from evaluation.shale.src.worker import MODES, audit

SYSTEMS = ('idax', *MODES)
METRICS = ('peak_gib', 'gib_s', 'elapsed_s', 'io_bytes')


def audit_attempt(out, graph, campaign, manifest, mode):
    meta, events = campaign
    if mode == 'idax':
        [case] = [c for c in manifest['cases'][graph['scenario']] if c['variant'] == 'C']
        result = read(out / 'result.json')
        audit_run(out, case, result, campaign, manifest)
        saved = read(out / 'idax-cuts.json')
        check(saved['runtime'] == result['runtime'] and saved['run_id'] == result['run_id']
              and len(saved['cuts']) == graph['snapshots']
              and all(c['run_id'] == result['run_id'] and c['events_sha256'] == graph['events_sha256']
                      and c['zero_payload_pages'] >= 0 and c['zero_record_pages'] >= 0 for c in saved['cuts']),
              'independent IDAX RAM evidence missing')
        return result
    folder = out / 'evidence'
    result = read(folder / 'result.json')
    check(mode in MODES and result['prototype'] == mode and result['kind'] == 'replay'
          and result['image'] == read(out / 'base.json') and result['image']['image'] == meta['image']
          and result['image']['build'] == manifest['builds']['integrated']['build_id'], 'wrong image or mode')
    audit(campaign, result)
    files, cleanup = read(folder / 'residency.json'), read(out / 'cleanup.json')
    check(cleanup['restored'] and cleanup['released'] and cleanup['ksm_active'] == '0'
          and len(files) == 5 and {Path(f['path']).name for f in files} ==
          {'base.raw', 'index.bin', 'layers.json', 'vmlinux', 'initrd'}
          and max(f['evicted_ns'] for f in files) <= min(f['checked_ns'] for f in files)
          and all(f['resident_bytes'] == 0 for f in files), 'invalid cleanup or zero-residency gate')
    raw, = [f for f in files if Path(f['path']).name == 'base.raw']
    check([raw[k] for k in ('device', 'inode', 'size', 'mtime_ns')] == result['image']['file_identity'],
          'different base at eviction')
    _audit_monitor(folder, result, max(f['checked_ns'] for f in files))
    cfg, resources = result['machine'], meta['resources']
    check(cfg['machine-config']['vcpu_count'] == resources['vcpu']
          and cfg['machine-config']['mem_size_mib'] == resources['memory_mib']
          and cfg['balloon']['free_page_reporting'] and cfg['machine-config']['track_dirty_pages'],
          'different machine')
    for sid, record in result['vms'].items():
        guest = record['guest']
        params = dict(guest['params'])
        check(int(params.pop('damon_reclaim.kdamond_pid')) > 0 and
              params == _params(boot_args(resources['memory_mib'])), 'different guest settings')
        dax = mode == 'shale-seal'
        storage = record['storage']
        key = 'upper.raw-' + str(record['upper_inode'])
        check(('dax=always' in guest['root']) == dax and len(storage) >= 2
              and all(flag == (('rw-s' if name == key else 'r--s') if dax else 'O_DIRECT')
                      for name, flag in storage.items()) and key in storage
              and (folder / sid / 'maps.txt').is_file(), 'wrong root I/O')
    return result


def metrics(name, mode, graph, campaign, result):
    events = result['events']
    io = result['io_delta']
    lifetimes = result['vm_lifetimes']
    peak = max(sum(other['start_ns'] <= v['start_ns'] < other['end_ns'] for other in lifetimes)
               for v in lifetimes)
    check(result['events_sha256'] == graph['events_sha256']
          and result['physical_restores'] == graph['restores'] and result['returned_tools'] == graph['tools']
          and result['verified_rollouts'] == graph['terminal_paths'], 'different graph coverage')
    return dict(scenario=name, mode=mode, events_sha256=graph['events_sha256'], run_id=result['run_id'],
                peak_gib=result['memory_peak_bytes'] / 2**30, gib_s=result['memory_gib_seconds'],
                elapsed_s=result['elapsed_ns'] / 1e9, io_bytes=io['rbytes'] + io['wbytes'],
                read_bytes=io['rbytes'], write_bytes=io['wbytes'], peak_live=peak,
                starts=graph['starts'], saves=graph['snapshots'], restores=result['physical_restores'],
                tools=result['returned_tools'], verified=result['verified_rollouts'],
                passed=result['successful_rollouts'], **_decisions(campaign[1], events))


def cut_rows(graph, mode, result):
    physical = physical_events(result['events'])
    by_id = {e['event_id']: e for e in physical}
    retired = {e['sandbox_id']:e for e in physical if e['kind'] == 'RETIRE'}
    saves = {e['checkpoint_id']:e for e in physical if e['kind'] == 'SNAPSHOT'}
    check(len(saves) == len(graph['cuts']), 'wrong cut count')
    for cut in graph['cuts']:
        save = saves[cut['id']]
        stop = retired[save['sandbox_id']]
        rec = result.get('vms', {}).get(save['sandbox_id'], {})
        capture = save.get('dax', {}).get('capture', {})
        phases = save.get('idax_phases', {})
        writer = cut.get('writer')
        for fork in physical:
            if fork['kind'] != 'FORK' or fork['snapshot_id'] != save['snapshot_id']:
                continue
            end = retired[fork['sandbox_id']]['start_ns']
            tools = [e for e in physical if e['kind'] == 'TOOL' and e['branch_id'] == fork['branch_id']
                     and e['group_id'] == fork['group_id'] and fork['end_ns'] <= e['start_ns'] < end]
            first = min(tools, key=lambda e:e['start_ns'], default=None)
            check(stop['end_ns'] <= fork['start_ns'] and (not first or first['end_ns'] <= end),
                  'restore order or tool boundary mismatch')
            yield dict(scenario=graph['scenario'], mode=mode, run_id=result['run_id'],
                       checkpoint=cut['id'], snapshot_id=save['snapshot_id'], owner=save['sandbox_id'],
                       writer_event=writer and writer['event'], writer_ns=writer and by_id[writer['event']]['elapsed_ns'],
                       save_ns=save.get('create_ns') if not rec else rec['snapshot_end_ns']-rec['snapshot_begin_ns'],
                       precopy_ms=rec.get('precopy_ms'), remaining_ms=rec.get('remaining_ms'),
                       freeze_ns=phases.get('freeze_ns'), seal_root_ns=phases.get('seal_root_ns'),
                       handoff_ns=phases.get('handoff_ns'), freeze_write_bytes=(
                           capture['freeze_end']-capture['freeze_start'] if capture else None),
                       ram_bytes=rec['ram_bytes'] if rec else save['ram_layers'][-1]['size'],
                       hold_ns=save['checkpoint_pause_ns'], exit_ns=stop['elapsed_ns'],
                       index_ns=rec['index_ready_ns']-rec['exit_ns'] if rec else None,
                       fork_event=fork['event_id'], branch=fork['branch_id'], restored=fork['sandbox_id'],
                       restore_ns=fork['elapsed_ns'], first_tool=first and first['event_id'],
                       first_tool_ns=first and first['elapsed_ns'],
                       restore_to_first_tool_ns=first and first['end_ns']-fork['start_ns'])


def pairs(group):
    if not all(mode in group for mode in SYSTEMS):
        return
    c = group['idax']
    for mode in MODES:
        other = group[mode]
        check(all(c[k] == other[k] for k in
                  ('scenario', 'events_sha256', 'selection_sha256', 'verified', 'tools', 'saves', 'restores')),
              'unpaired graph')
        pair = dict(scenario=c['scenario'], reference=mode, events_sha256=c['events_sha256'],
                    same_feedback=c['shared_feedback_sha256'] == other['shared_feedback_sha256'],
                    same_rewards=c['rewards'] == other['rewards'], same_verifiers=c['verifiers'] == other['verifiers'])
        for metric in METRICS:
            pair[metric + '_saved'] = other[metric] - c[metric]
            pair[metric + '_fraction'] = 1 - c[metric] / other[metric] if other[metric] else None
        yield pair


def publish(root, plan, campaigns, manifest):
    check(identity(plan) == manifest['plan_sha256'] == read(root / 'protocol.json')['plan_sha256'],
          'selection changed')
    attempts, rows, cuts, diffs = [], [], [], []
    for graph in plan['graphs']:
        name = graph['scenario']
        group = {}
        for mode in SYSTEMS:
            for out in sorted((root / mode / name).glob('attempt-*')):
                status = read(out / 'status.json')
                attempts.append(dict(scenario=name, mode=mode, path=str(out.relative_to(root)),
                                     status=status['status'], error=status.get('error'), reason=status['reason'],
                                     start_ns=status['start_ns'], end_ns=status['end_ns']))
                if status['status'] != 'PASS':
                    continue
                check(mode not in group, 'duplicate successful attempt')
                r = audit_attempt(out, graph, campaigns[name], manifest, mode)
                group[mode] = metrics(name, mode, graph, campaigns[name], r)
                cuts.extend(cut_rows(graph, mode, r))
                rows.append(group[mode])
        diffs.extend(pairs(group))
    attempts.sort(key=lambda x:x['start_ns'])
    check(all(a['end_ns'] <= b['start_ns'] for a,b in zip(attempts, attempts[1:])), 'overlapping runs')
    destination = root.parents[1] / 'results' / root.name
    destination.mkdir(parents=True, exist_ok=True)
    for file, records in [('metrics', rows), ('cuts', cuts), ('pairs', diffs), ('attempts', attempts)]:
        content = as_csv(records) if records else b''
        for base in (root, destination):
            (base / (file + '.csv')).write_bytes(content)
    note = ['# IDAX 与本地 Shale 原型', '',
            f'冻结 {len(plan["graphs"])} 张图，{len(rows)} 次回放通过核验，{len(diffs)//2} 张完成三方配对。',
            '仅报告本机原型。每组一次，未估计方差。负节省率表示 IDAX 开销更高。', '',
            '| 图 | 对照 | 峰值节省 | GiB·s 节省 | 墙钟节省 | 终验一致 | 公共反馈一致 |',
            '|---|---|---:|---:|---:|---|---|']
    for row in diffs:
        ok = row['same_rewards'] and row['same_verifiers']
        note.append(f'| {row["scenario"]} | {row["reference"]} | {row["peak_gib_fraction"]:.1%} | '
                    f'{row["gib_s_fraction"]:.1%} | {row["elapsed_s_fraction"]:.1%} | '
                    f'{"是" if ok else "否"} | {"是" if row["same_feedback"] else "否"} |')
    note.extend(['', '绝对值见 metrics.csv，按物理恢复分列的阶段见 cuts.csv。'
                 '同一快照的保存与写入会在多行重复，不能按行求和。失败回执见 attempts.csv。', ''])
    (destination / 'summary.md').write_text('\n'.join(note))
