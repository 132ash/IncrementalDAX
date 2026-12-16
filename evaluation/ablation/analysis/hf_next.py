"""Export the HF input × parent-policy screen from audited replays.

Read RAM only after measurement and cleanup. A "cut" is a logical snapshot,
even when its continuing branch is replaced. Restore lists put the replaced
parent first, then its direct children, and never include an in-place resume.
"""
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from evaluation.rollout.events import check
from evaluation.rollout.replay import physical_events
from ..audit import validate_transfer
from .fork_timing import MARKER, _cut, _first_tools, _hf_access, _hf_proxies, _join, _paths, _storage, _write
from .hf_memory import GUEST, PAGE, inspect_layer, model, recorded_layer


KEYS = ('batch', 'input', 'parent', 'variant', 'events_sha256', 'run_id', 'receipt')
COSTS = ('peak_gib', 'gib_s', 'elapsed_s')
SPLIT = ('base_installed_pages', 'incremental_installed_pages')


def _handoff(snapshot):
    capture = snapshot.get('dax', {}).get('capture', {})
    split = {key: capture.get(key) for key in SPLIT}
    if any(key in capture for key in SPLIT):
        check(all(type(n) is int and n >= 0 for n in split.values())
              and sum(split.values()) == capture['installed_pages'], 'wrong handoff source totals')
    return split


def _timing(cut, paths, observed, lifecycle, policy):
    """Join the first *own* command on each suffix to its physical VM and restore."""
    snapshot = observed[cut['snapshot_event']]
    owner, turn = cut['parent'], cut['cut_turn']
    retire, replacement = snapshot.get('parent_retire'), snapshot.get('parent_restore')
    check((retire is not None) == (replacement is not None) == (policy == 'restore'), 'wrong parent policy')
    branches = cut['children'].split('|')
    forks = [observed[k] for k in cut['fork_events'].split('|')]
    if replacement:
        check(retire['sandbox_id'] == snapshot['sandbox_id']
              and retire['end_ns'] <= snapshot['end_ns'], 'wrong old parent exit')
        forks.insert(0, replacement)
        branches.insert(0, owner)
    check(len({f['sandbox_id'] for f in [snapshot, *forks]}) == len(forks) + 1,
          'successors reuse the old VM')
    timing_cut = dict(cut, children=_join(branches), fork_events=_join(f['event_id'] for f in forks))
    details = _first_tools(timing_cut, paths, observed)
    first = [observed[eid] for eid in details['first_tool_events'].split('|')]
    owner_tool = observed[paths[owner][turn]['event_id']]
    check(owner_tool['branch_id'] == owner and snapshot['end_ns'] <= owner_tool['start_ns'],
          'wrong first parent command')
    phases = [lifecycle[f['sandbox_id']] for f in forks]
    for f, p in zip(forks, phases, strict=True):
        check(f['snapshot_id'] == snapshot['snapshot_id'] == p['snapshot_id']
              and f['parent_branch_id'] == owner and f['parent_turn_id'] == turn
              and f['start_ns'] >= snapshot['end_ns'], 'restore does not follow its own checkpoint')
    source = snapshot['start_ns']
    return dict(old_parent_vm=snapshot['sandbox_id'],
                parent_vm=(replacement or snapshot)['sandbox_id'],
                parent_exit_ns=retire['elapsed_ns'] if retire else None,
                parent_first_tool=owner_tool['event_id'],
                parent_save_to_first_tool_ns=owner_tool['end_ns'] - source,
                physical_restores=len(forks), restored_branches=_join(branches),
                restored_vms=_join(f['sandbox_id'] for f in forks),
                ram_diskseq=forks[0]['ram_backing']['diskseq'],
                vm_queue_ns=_join(f['vm_queue_ns'] for f in forks),
                restore_request_ns=_join(p['restore_request_ns'] for p in phases),
                reconnect_ns=_join(p['reconnect_ns'] for p in phases),
                **details, restore_to_first_tool_ns=_join(
                    t['end_ns'] - f['start_ns'] for t, f in zip(first, forks, strict=True)),
                save_to_all_first_tools_ns=max(t['end_ns'] for t in [owner_tool, *first]) - source)


def _memory_samples(samples, origin, snapshot, forks):
    """A single cgroup sample is simultaneous. Do not sum these samples across cuts."""
    row = {}
    for stage, anchor in [('before', snapshot['start_ns']),
                          ('saved', snapshot['create_start_ns'] + snapshot['create_ns'] - origin),
                          ('restored', max(f['end_ns'] for f in forks))]:
        target = origin + anchor
        if stage == 'before':
            sample = next(s for s in reversed(samples) if s['monotonic_ns'] <= target)
        else:
            sample = next(s for s in samples if s['monotonic_ns'] >= target)
        row[stage + '_sample_ns'] = sample['monotonic_ns'] - origin
        row[stage + '_current'] = sample['memory_current']
        for field in ('anon', 'file'):
            row[stage + '_' + field] = sample['memory_stat'][field]
    return row


def _inputs(meta, events, observed):
    """Version identity includes the writer event, even if two guest inode numbers match."""
    spec = meta['hf_input']
    if spec.get('protocol') == 'frozen':
        # The original cp/cmp commands report neither inode numbers nor guest copy times.
        check(not any('hf_action' in e['payload'] for e in events), 'injected HF tool')
        return {e['event_id']: dict(action='acquire', bytes=None, elapsed_ns=None, source=None, copy=None)
                for e in events if e['kind'] == 'TOOL' and _write('hf', e) == MARKER['hf']}
    transfers = {}
    for e in events:
        action = e['payload'].get('hf_action')
        if not action:
            continue
        tool = observed[e['event_id']]
        record = tool['hf_input']
        validate_transfer(spec, action, record)
        transfers[e['event_id']] = record
    check([r['action'] for r in transfers.values()] == ['inspect', 'config', 'acquire', 'acquire']
          and len({r['source']['inode'] if r['source'] else None for r in transfers.values()}) == 1,
          'expected two independent acquisitions and one input source')
    return transfers


def _acquire_windows(transfers, observed):
    """Join both independent writers on the host clock, excluding inspect and config."""
    windows = {}
    for eid, transfer in transfers.items():
        if transfer['action'] == 'acquire':
            tool = observed[eid]
            start, end = tool['start_ns'], tool['end_ns']
            check(tool['kind'] == 'TOOL' and 0 <= start < end, 'invalid acquisition tool window')
            windows[eid] = start, end
    check(len(windows) == 2, 'expected two acquisition tool windows')
    (a, b), (c, d) = windows.values()
    overlap = max(0, min(b, d) - max(a, c))
    union = (b - a) + (d - c) - overlap
    return windows, dict(acquire_tool_union_s=union / 1e9, acquire_tool_overlap_s=overlap / 1e9)


def _cut_inputs(cut, transfers):
    version = None if cut['before_task_write'] else cut['first_task_write_events'].split('|')[0]
    transfer = transfers[version] if version else next(iter(transfers.values()))
    files = {k: transfer[k] for k in ('source', 'copy') if transfer[k]}
    return files, dict(weight_version=version, source_inode=files.get('source', {}).get('inode'),
                       copy_inode=files.get('copy', {}).get('inode'),
                       acquire_bytes=transfer['bytes'] if version else None,
                       acquire_ns=transfer['elapsed_ns'] if version else None)


def _four_ready(events):
    """Intersection of the four final VMs' ready-to-retire windows, on the host clock."""
    ready = {e['sandbox_id']: e['end_ns'] for e in physical_events(events) if e['kind'] in ('START', 'FORK')}
    # Logical RETIREs exclude the intermediate parent exits nested under SNAPSHOT.
    end = {e['sandbox_id']: e['start_ns'] for e in events if e['kind'] == 'RETIRE'}
    check(len(end) == 4 and all(ready[vm] <= stop for vm, stop in end.items()), 'invalid HF leaf lifetimes')
    return max(0, min(end.values()) - max(ready[vm] for vm in end)) / 1e9


def _run(root, run, campaign, weights):
    meta, events = campaign
    path = root / run['receipt']
    result = json.loads(path.read_bytes())
    policy, native = run['parent'], run['variant'] in ('S', 'C')
    check(run['status'] == result['status'] == 'PASS' and run['batch'] == root.name
          and all(result[k] == run[k] for k in ('batch', 'variant', 'run_id', 'events_sha256'))
          and meta['events_sha256'] == run['events_sha256'] and meta['hf_input']['input'] == run['input']
          and result['parent_policy'] == policy and policy in ('resume', 'restore'), 'wrong HF receipt')
    check(not native or result['guest_kernel_sha256'] == GUEST, 'unknown guest inode layout')
    physical = physical_events(result['events'])
    observed = {e['event_id']: e for e in physical}
    lifecycle = {f['sandbox_id']: f for f in result['lifecycle'] if f['operation'] == 'fork'}
    restores = [e for e in physical if e['kind'] == 'FORK']
    check(len(lifecycle) == len(restores) == result['physical_restores'] == (6 if policy == 'restore' else 3),
          'incorrect physical restore count')
    transfers = _inputs(meta, events, observed)
    windows, acquisition = _acquire_windows(transfers, observed)
    samples = [json.loads(line) for line in (path.parent / 'monitor/host-timeseries.jsonl').read_bytes().splitlines()]
    paths, children = _paths(events)
    storage = _storage(physical, native)
    proxies = _hf_proxies(events)
    cuts = []
    for e in events:
        if e['kind'] != 'SNAPSHOT':
            continue
        snapshot = observed[e['event_id']]
        cut = _cut('hf', e, paths, children, set())
        name = e['branch_id'].removeprefix('g0-') + '@' + str(e['turn_id'])
        forks = [f for f in restores if f['snapshot_id'] == snapshot['snapshot_id']]
        identities, version = _cut_inputs(cut, transfers)
        start, end = windows[version['weight_version']] if version['weight_version'] else (None, None)
        layer = recorded_layer(Path(result['runtime']), snapshot)
        memory = inspect_layer(layer, weights if native else None, identities=identities if native else {})
        row = {k: run[k] for k in KEYS}
        row.update(cut=name, snapshot_event=e['event_id'], snapshot_id=snapshot['snapshot_id'],
                   logical_parent=e['branch_id'], create_ns=snapshot['create_ns'],
                   checkpoint_pause_ns=snapshot['checkpoint_pause_ns'], **storage[e['event_id']],
                   acquire_tool_start_ns=start, acquire_tool_end_ns=end, **_handoff(snapshot), **version, **memory,
                   **_timing(cut, paths, observed, lifecycle, policy),
                   **_memory_samples(samples, result['rollout_start_monotonic_ns'], snapshot, forks),
                   **_hf_access(cut, paths, proxies, observed))
        cuts.append(row)
    check(sorted(c['cut'] for c in cuts) == ['r1@2', 'r1@6', 'r2@5']
          and {c['weight_version'] for c in cuts} == {None, *windows}
          and len({c['layer_sha256'] for c in cuts}) == 3
          and sum(c['physical_restores'] for c in cuts) == len(restores), 'incomplete HF graph')
    if native:
        for field in ('installed_pages', 'new_sources', 'new_source_live_bytes'):
            check(sum(c[field] for c in cuts) == run[field], 'wrong sealed storage totals')
    metric = {k: run[k] for k in (*KEYS, 'status', 'image_digest', 'config_id', *COSTS, 'verified',
                                   'passed', 'forks', 'sample_current_gib', 'sample_anon_gib', 'sample_file_gib')}
    instrumented = meta['hf_input'].get('protocol') != 'frozen'
    metric.update(physical_restores=len(restores),
                  input_bytes=sum(t['bytes'] for t in transfers.values()) if instrumented else None,
                  peak_live=result['peak_live'], four_ready_s=_four_ready(result['events']),
                  input_s=sum(t['elapsed_ns'] for t in transfers.values()) / 1e9 if instrumented else None,
                  parent_exit_s=sum(c['parent_exit_ns'] or 0 for c in cuts) / 1e9, **acquisition)
    for field in ('create_ns', 'handoff_ns', 'installed_pages', *SPLIT,
                  'payload_pages', 'zero_payload_pages', 'zero_record_pages'):
        values = [c[field] for c in cuts]
        metric[field] = None if None in values else sum(values)
    return metric, cuts


def write_results(root, rows, campaigns, *, output=None):
    """Audit a prefix of cases.csv and optionally export it outside the original batch."""
    root = Path(root)
    output = root if output is None else Path(output)
    with (root / 'cases.csv').open(newline='') as stream:
        cases = list(csv.DictReader(stream))
    check(0 < len(rows) <= len(cases) and len({r['run_id'] for r in rows}) == len(rows),
          'empty, extra or repeated HF receipt')
    metrics, cuts = [], []
    weights = model() if any(r['variant'] in ('S', 'C') for r in rows) else None
    for case, run in zip(cases, rows):
        check(all(case[k] == run[k] for k in ('input', 'parent', 'variant')), 'incorrect HF case order')
        campaign = campaigns[case['input']]
        frozen = campaign[0].get('hf_input', {}).get('protocol') == 'frozen'
        check(case['source_events_sha256'] == campaign[0]['source_events_sha256']
              and (case['source_events_sha256'] == run['events_sha256']) == frozen, 'wrong HF event provenance')
        metric, saved = _run(root, run, campaign, weights)
        check(metric['physical_restores'] == int(case['restores']), 'restores differ from plan')
        metric['source_events_sha256'] = case['source_events_sha256']
        metrics.append(metric)
        cuts.extend(saved)
    products = {'metrics.csv': metrics, 'cuts.csv': cuts}
    # Resume repeats the first three audits. Preserve both published tables
    # until all previously exported runs have passed the new audit.
    if len(rows) < len(cases):
        for name, data in products.items():
            path = output / name
            if path.exists():
                with path.open(newline='') as stream:
                    if sum(1 for _ in csv.DictReader(stream)) > len(data):
                        return metrics, cuts
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as stage:
        for name, data in products.items():
            with (Path(stage) / name).open('w', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=list(data[0]), lineterminator='\n')
                writer.writeheader()
                writer.writerows(data)
        for name in products:
            (Path(stage) / name).replace(output / name)
    return metrics, cuts


def report(metrics, cuts):
    """Render only observed groups and matched contrasts. Single runs have no error bars."""
    runs = {(r['input'], r['parent'], r['variant']): r for r in metrics}
    check(len(runs) == len(metrics) > 0 and len(cuts) == 3 * len(runs), 'incomplete or duplicate observations')
    lines = [f"# HF TVCache 配对测量 · {metrics[0]['batch']}", '',
             f"共 {len(runs)} 次回放，{len(cuts)} 次保存，每个组合一次。终验未通过的路径仍计入分母。",
             "S 为 Static DAX，C 为完整 IDAX，A 为锁定的 AgentENV。每台 VM 使用 2 vCPU、8 GiB RAM。",
             '', '## 整图开销', '',
             '| 输入 | 父路 | 系统 | 峰值 GiB | GiB·s | 墙钟 s | 物理恢复 | 终验通过 | 最多存活 VM | 四路就绪重叠 s | 输入 MiB | guest 输入累计 s | 获取工具并集 s | 获取工具交集 s |',
             '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for (data, parent, variant), r in runs.items():
        inputs = '— | —' if r['input_bytes'] is None else f"{r['input_bytes']/2**20:.3f} | {r['input_s']:.3f}"
        lines.append(f"| {data} | {parent} | {variant} | {r['peak_gib']:.3f} | {r['gib_s']:.3f} | "
                     f"{r['elapsed_s']:.3f} | {r['physical_restores']} | {r['passed']}/{r['verified']} | "
                     f"{r['peak_live']} | {r['four_ready_s']:.3f} | "
                     f"{inputs} | "
                     f"{r['acquire_tool_union_s']:.3f} | {r['acquire_tool_overlap_s']:.3f} |")
    lines.extend(['', '四路就绪重叠为四台终验 VM 均已启动或恢复完毕，且均未开始退出的时长。'
                  '它反映并发机会，不能证明四路同时访问了同一文件。', '',
                  ('封存的离线命令仅记录两次 cp/cmp 的宿主时间窗，未测量 guest 输入字节、耗时和 inode。'
                   if metrics[0]['input_bytes'] is None else
                  'guest 输入累计耗时包括检查、配置读取与两次独立获取，并发时段会重复计入。'
                  '宿主按两次获取命令的起止时间计算墙钟区间，包含解释器启动和通信开销。'
                  '并集表示至少一条获取命令在运行的时长，交集表示两条同时运行的时长。')])
    if any(r['input'] == 'stream' for r in metrics):
        lines.extend(['', '流式组经只读 HTTP 服务从 Hugging Face 获取文件，公网访问耗时计入整图墙钟，'
                       '带宽波动也可能改变两棵子树的并发时间。'])
    contrasts = []
    for axis, baseline, target in ((2, 'S', 'C'), (1, 'resume', 'restore'), (0, 'image', 'stream')):
        for key, reference in runs.items():
            other = key[:axis] + (target,) + key[axis+1:]
            if key[axis] != baseline or other not in runs:
                continue
            fixed = ' / '.join(key[:axis] + key[axis+1:])
            rates = ' | '.join(f"{1 - runs[other][cost]/reference[cost]:.2%}" for cost in COSTS)
            contrasts.append(f'| {fixed} | {baseline} → {target} | {rates} |')
    if contrasts:
        lines.extend(['', '## 配对差异', '',
                      '按未舍入值计算 1 − 目标 / 参照。正值表示开销降低。仅列有对应回放的对照。',
                      '', '| 固定条件 | 参照 → 目标 | 峰值 | GiB·s | 墙钟 |',
                      '| --- | --- | ---: | ---: | ---: |', *contrasts])

    lines.extend(['', '## 保存与后继', '',
                  '每行合计三次保存。RAM 正文只计当前层实际存储的页，全零正文排除稀疏 ZERO 记录。'
                  '交接按每次安装的页数累计，含权重以外的文件。首次工具计到父路和直接子路都完成各自首条命令，'
                  '其中包含每次保存后的 100 ms 停留和排队。各列可重叠，不能相加还原墙钟。空缺用 — 表示。',
                  '', '| 输入 | 父路 | 系统 | 保存 s | 旧父退出 s | 保存至首次工具 s | 交接 s | 基底页 | 增量页 | RAM 正文 MiB | 全零 MiB |',
                  '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |'])
    for (data, parent, variant), r in runs.items():
        group = [c for c in cuts if c['run_id'] == r['run_id']]
        check(len(group) == 3, 'missing measurements for ' + r['run_id'])
        first = sum(c['save_to_all_first_tools_ns'] for c in group) / 1e9
        handoff = '—' if r['handoff_ns'] is None else f"{r['handoff_ns']/1e9:.4f}"
        split = ' | '.join('—' if r[k] is None else str(r[k]) for k in SPLIT)
        lines.append(f"| {data} | {parent} | {variant} | {r['create_ns']/1e9:.3f} | "
                     f"{r['parent_exit_s']:.3f} | {first:.3f} | {handoff} | {split} | "
                     f"{r['payload_pages']*PAGE/2**20:.2f} | {r['zero_payload_pages']*PAGE/2**20:.2f} |")
    lines.extend(['', '## 权重驻留与宿主采样', '',
                  '每行对应一次写后保存。源和目标分别列出 guest 普通缓存 / 共享映射页数，'
                  '版本按写入事件区分。宿主列为同一回放 cgroup 的瞬时读数，包括其他并行路径。'
                  '保存前取前一条采样，恢复后取所有直接恢复就绪后的首条采样。'
                  '共享映射页数不能直接换算为去重后的宿主物理内存。A 未解析 guest inode。',
                  '', '| 输入 | 父路 | 系统 | 切点 | 版本 | 镜像源页 | 目标页 | 保存前 GiB | 恢复后 GiB | 其中 anon GiB | 其中 file GiB |',
                  '| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |'])
    for c in cuts:
        if c['variant'] == 'A' or not c['weight_version']:
            continue
        cells = ' | '.join('—' if c[k + '_regular'] is None
                           else f"{c[k+'_regular']} / {c[k+'_shared']}" for k in ('source', 'copy'))
        current = ' | '.join(f"{c[k]/2**30:.3f}" for k in (
            'before_current', 'restored_current', 'restored_anon', 'restored_file'))
        lines.append(f"| {c['input']} | {c['parent']} | {c['variant']} | {c['cut']} | "
                     f"{c['weight_version']} | {cells} | {current} |")
    return '\n'.join(lines) + '\n'
