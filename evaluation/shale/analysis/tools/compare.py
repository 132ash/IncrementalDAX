"""Summarize audited Shale CSVs without loading images, runtime trees or host traces."""
import argparse
from collections import defaultdict
import csv
import json
from math import isclose, isfinite
from pathlib import Path
from statistics import median

MODES = ('idax', 'shale-blk', 'shale-seal')
LABEL = dict(zip(MODES, ('IDAX', 'blk', 'Seal')))
BASE = Path(__file__).resolve().parents[2]
GIB = 2**30
NS = 10**9
PHASES = ('save_ns', 'exit_ns', 'hold_ns', 'precopy_ms', 'remaining_ms', 'index_ns',
          'freeze_ns', 'seal_root_ns', 'handoff_ns', 'freeze_write_bytes')
PAIRED = ('peak_gib', 'gib_s', 'elapsed_s', 'read_gib', 'write_gib', 'io_gib', 'writer_s',
          'save_s', 'exit_s', 'restore_median_ms', 'restore_to_first_tool_median_ms')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def table(root, name):
    with (root / (name + '.csv')).open(newline='', encoding='utf-8') as stream:
        return list(csv.DictReader(stream))


def number(s):
    n = float(s)
    require(isfinite(n) and n >= 0, 'expected a nonnegative measurement')
    return n


def durations(metric, cuts):
    """The input repeats one save per fork, and can repeat a writer across saves."""
    saves, writers, forks = {}, {}, {}
    restore, first = [], []
    for row in cuts:
        key = (row['scenario'], row['mode'], row['run_id'])
        require(key == (metric['scenario'], metric['mode'], metric['run_id']), 'foreign restore')
        snap, fork, writer = row['checkpoint'], row['fork_event'], row['writer_event']
        identity = tuple(row[k] for k in ('snapshot_id', 'owner', 'writer_event', 'writer_ns', *PHASES))
        require(snap and identity == saves.setdefault(snap, identity), 'inconsistent repeated checkpoint')
        require(fork and fork not in forks, 'duplicate physical restore')
        forks[fork] = (snap, row['branch'], row['first_tool'])
        restore.append(number(row['restore_ns']) / 1e6)
        require(bool(row['first_tool']) == bool(row['restore_to_first_tool_ns']), 'partial first-tool receipt')
        if row['first_tool']:
            first.append(number(row['restore_to_first_tool_ns']) / 1e6)
        require(bool(writer) == bool(row['writer_ns']), 'partial writer receipt')
        if writer:
            ns = number(row['writer_ns'])
            require(writers.setdefault(writer, ns) == ns, 'one writer has conflicting times')
    require(len(saves) == int(metric['saves']) and len(forks) == int(metric['restores']),
            'checkpoint or restore count mismatch')
    unique = {r['checkpoint']:r for r in cuts}

    def phase(name):
        values = [r[name] for r in unique.values() if r[name] != '']
        require(not values or len(values) == len(saves), 'partial phase measurements')
        if not values:
            return None
        return sum(map(number, values)) / (NS if name.endswith('_ns') else 1000 if name.endswith('_ms') else GIB)

    sums = {name.rsplit('_', 1)[0] + ('_gib' if name.endswith('_bytes') else '_s'): phase(name)
            for name in PHASES}
    require(not saves or all(sums[f] is not None for f in ('save_s', 'hold_s', 'exit_s')), 'missing phase')
    timing = dict(saves=len(saves), restores=len(restore), writer_count=len(writers),
                  writer_events='|'.join(sorted(writers)), writer_s=sum(writers.values()) / NS if writers else None,
                  **sums, first_tools=len(first), restore_median_ms=median(restore) if restore else None,
                  restore_to_first_tool_median_ms=median(first) if first else None)
    topology = (forks, {snap:r['writer_event'] for snap,r in unique.items()})
    return timing, topology


def summarize(metrics, cuts):
    grouped, evidence = defaultdict(list), defaultdict(dict)
    for cut in cuts:
        grouped[cut['run_id']].append(cut)
    rows, pairs, seen = [], [], set()
    for m in metrics:
        name, mode, rid = m['scenario'], m['mode'], m['run_id']
        require(mode in MODES and rid and rid not in seen and mode not in evidence[name], 'duplicate run')
        seen.add(rid)
        timing, topology = durations(m, grouped.pop(rid, []))
        reads, writes = int(m['read_bytes']), int(m['write_bytes'])
        require(min(reads, writes) >= 0 and int(m['io_bytes']) == reads + writes, 'I/O total differs')
        r = dict(scenario=name, mode=mode, events_sha256=m['events_sha256'], run_id=rid,
                 verified=int(m['verified']), passed=int(m['passed']), peak_live=int(m['peak_live']),
                 peak_gib=number(m['peak_gib']), gib_s=number(m['gib_s']), elapsed_s=number(m['elapsed_s']),
                 read_gib=reads / GIB, write_gib=writes / GIB, io_gib=(reads + writes) / GIB, **timing)
        evidence[name][mode] = m, topology, r
        rows.append(r)
    require(not grouped, 'unmatched cuts, reload the batch after publication')
    for name, group in evidence.items():
        if set(group) != set(MODES):
            continue
        identity, topology, c = group['idax']
        for mode in MODES[1:]:
            ref, other_topology, b = group[mode]
            require(topology == other_topology and all(identity[k] == ref[k] for k in
                    ('events_sha256', 'verified', 'starts', 'tools', 'saves', 'restores', 'selection_sha256')),
                    'different graph, command boundaries or selection')
            p = dict(scenario=name, reference=mode, events_sha256=c['events_sha256'],
                     idax_run=c['run_id'], reference_run=b['run_id'],
                     same_feedback=identity['shared_feedback_sha256'] == ref['shared_feedback_sha256'],
                     same_rewards=identity['rewards'] == ref['rewards'],
                     same_verifiers=identity['verifiers'] == ref['verifiers'])
            for field in PAIRED:
                x, y = c[field], b[field]
                p[field + '_saved'] = y - x if y is not None and x is not None else None
                p[field + '_fraction'] = 1 - x / y if y and x is not None else None
            pairs.append(p)
    return rows, pairs


def cross_check(pairs, prior):
    """Recompute all published pair columns independently, including raw I/O bytes."""
    by_key = {(p['scenario'], p['reference']):p for p in prior}
    require(len(by_key) == len(prior) == len(pairs), 'pair inventory differs')
    for p in pairs:
        expected = by_key[p['scenario'], p['reference']]
        require(all(str(p[k]) == expected[k] for k in ('events_sha256', 'same_feedback', 'same_rewards',
                                                       'same_verifiers')), 'different pair identity or verdict')
        for metric in ('peak_gib', 'gib_s', 'elapsed_s', 'io_gib'):
            key = 'io_bytes' if metric == 'io_gib' else metric
            for suffix in ('_saved', '_fraction'):
                value = p[metric + suffix]
                if value is None:
                    require(expected[key + suffix] == '', 'unexpected zero-baseline fraction')
                    continue
                if key == 'io_bytes' and suffix == '_saved':
                    value *= GIB
                require(isclose(value, float(expected[key + suffix]), abs_tol=1e-12),
                        'inconsistent published pair')


def check_archives(root, attempts, rows):
    """Check archived measurements and retirement without opening any backing images."""
    def read(path):
        return json.loads(path.read_bytes())

    protocol = read(root / 'protocol.json')
    require(protocol['plan_sha256'] == read(root / 'inputs.json')['plan_sha256'], 'wrong archive batch')
    runtime = Path(protocol['target']['runtime_root'])
    by_key = {(r['scenario'], r['mode']):r for r in rows}
    verified = []
    for attempt in attempts:
        if attempt['status'] != 'PASS':
            continue
        name, mode = attempt['scenario'], attempt['mode']
        row = by_key[name, mode]
        path = root / attempt['path']
        require(path.parent == root / mode / name and path.name.startswith('attempt-')
                and read(path / 'status.json')['status'] == 'PASS', 'wrong attempt')
        folder = path if mode == 'idax' else path / 'evidence'
        result = read(folder / 'result.json')
        require(result['run_id'] == row['run_id'] and result['status'] == 'PASS'
                and result['events_sha256'] == row['events_sha256']
                and result['memory_peak_bytes'] / GIB == row['peak_gib']
                and result['memory_gib_seconds'] == row['gib_s']
                and result['elapsed_ns'] / NS == row['elapsed_s']
                and result['io_delta']['rbytes'] / GIB == row['read_gib']
                and result['io_delta']['wbytes'] / GIB == row['write_gib']
                and (folder / 'monitor/host-timeseries.jsonl').stat().st_size > 0, 'missing or altered audit row')
        zeros = payload = None
        if mode == 'idax':
            scratch = Path(result['runtime'])
            saved = read(path / 'idax-cuts.json')
            receipt = read(path / 'pre-run-backing-residency.json')
            files = receipt['files']
            require(receipt['status'] == 'PASS' and receipt['resident_bytes'] == 0
                    and result['service_cleanup']['verified'] and scratch.parent == runtime / 'idax-full'
                    and saved['run_id'] == row['run_id'] and saved['runtime'] == str(scratch)
                    and len(saved['cuts']) == row['saves']
                    and sum(c['physical_restores'] for c in saved['cuts']) == row['restores'],
                    'incomplete retained IDAX cut evidence')
            zeros = sum(c['zero_record_pages'] for c in saved['cuts'])
            payload = sum(c['payload_pages'] for c in saved['cuts'])
        else:
            scratch = runtime.parent / mode / name / path.name
            files = read(folder / 'residency.json')
            cleanup = read(path / 'cleanup.json')
            require(len(files) == 5 and cleanup['released'] and cleanup['restored']
                    and cleanup['ksm_active'] == '0' and result['kind'] == 'replay'
                    and result['prototype'] == mode, 'incomplete prototype cleanup')
        require(files and all(f['resident_bytes'] == 0 for f in files)
                and max(f['checked_ns'] for f in files) <= result['rollout_start_monotonic_ns'],
                'missing cold start')
        # Use lstat so a permission error is never misreported as successful retirement.
        try:
            scratch.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError(f'unreleased runtime for {mode}/{name}')
        verified.append(dict(scenario=name, mode=mode, run_id=row['run_id'], cold_files=len(files),
                             resident_bytes=0, scratch_removed=True, idax_zero_record_pages=zeros,
                             idax_payload_pages=payload))
    return verified


def render(rows, pairs, failures):
    lines = ['# IDAX 与本地 Shale 原型的逐图比较', '',
             f'已核验 {len(rows)} 次回放，完成 {len(pairs)//2} 张三方配对，另有 {len(failures)} 次未通过。'
             '各图均为单次测量。', '',
             '| 图 | 系统 | 终验 | 峰值 GiB | GiB·s | 读 GiB | 写 GiB | 墙钟 s |',
             '|---|---|---|---:|---:|---:|---:|---:|']
    for r in rows:
        lines.append(f'| {r["scenario"]} | {LABEL[r["mode"]]} | {r["passed"]}/{r["verified"]} | '
                     f'{r["peak_gib"]:.3f} | {r["gib_s"]:.2f} | {r["read_gib"]:.3f} | '
                     f'{r["write_gib"]:.3f} | {r["elapsed_s"]:.2f} |')
    lines += ['', '| 图 | 系统 | 产物命令 s | 保存次数 | 保存 s | 旧父退出 s | 恢复次数 | 恢复至首工具结束中位数 ms |',
              '|---|---|---:|---:|---:|---:|---:|---:|']
    def fmt(n, spec='.3f'):
        return '—' if n is None else format(n, spec)
    for r in rows:
        lines.append(f'| {r["scenario"]} | {LABEL[r["mode"]]} | {fmt(r["writer_s"])} | {r["saves"]} | '
                     f'{fmt(r["save_s"])} | {fmt(r["exit_s"])} | {r["restores"]} | '
                     f'{fmt(r["restore_to_first_tool_median_ms"], ".1f")} |')
    lines += ['', '## IDAX 相对对照的节省率', '',
              '| 图 | 对照 | 峰值 | 积分 | 读 | 写 | 墙钟 | 产物命令 | 保存 | 公共反馈一致 | 终验一致 |',
              '|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|']
    for p in pairs:
        columns = [fmt(p[key + '_fraction'], '.1%') for key in
                   ('peak_gib', 'gib_s', 'read_gib', 'write_gib', 'elapsed_s', 'writer_s', 'save_s')]
        verdict = p['same_rewards'] and p['same_verifiers']
        lines.append(f'| {p["scenario"]} | {LABEL[p["reference"]]} | ' + ' | '.join(columns)
                     + f' | {"是" if p["same_feedback"] else "否"} | {"是" if verdict else "否"} |')
    lines += ['', '节省率按 1 − IDAX / 对照计算，负值表示 IDAX 开销更高。表格中的横线表示缺少该阶段或分母为零。',
              '', '读写量取宿主 cgroup 的 I/O 增量，包含快照和其他设备活动。它不能直接表示 guest 文件读取。'
              '原型的控制进程与 VMM 同组，IDAX 使用服务 cgroup。', '',
              '产物命令按冻结图中的工具事件去重，耗时包含构建及同条命令内的其他工作。'
              '保存和旧父退出均按唯一切点累计，不含额外的 100 ms 停留。原型保存包含 RAM 起始文件复制、预复制与暂停，'
              '索引生成计入旧父退出。IDAX 保存包含冻结、封层和交接。恢复到首个工具结束按实际执行该工具的后继取中位数。'
              '各阶段可能并发，整图成本以墙钟为准。', '']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=BASE / 'results/s16')
    parser.add_argument('--out', type=Path, help='new directory for Markdown and CSVs, default prints Markdown')
    parser.add_argument('--artifacts', type=Path, help='also check raw receipts, residency and runtime cleanup')
    args = parser.parse_args()
    runs = table(args.root, 'metrics')
    attempts = table(args.root, 'attempts')
    require(runs and sorted((r['scenario'], r['mode']) for r in runs) ==
            sorted((r['scenario'], r['mode']) for r in attempts if r['status'] == 'PASS'),
            'incomplete run inventory')
    rows, pairs = summarize(runs, table(args.root, 'cuts'))
    cross_check(pairs, table(args.root, 'pairs'))
    report = render(rows, pairs, [r for r in attempts if r['status'] != 'PASS'])
    archives = check_archives(args.artifacts, attempts, rows) if args.artifacts else []
    if archives:
        report += (f'\n已复核 {len(archives)} 份成功回执的原始指标及零驻留记录。对应的一次性运行目录均已释放。'
                   '上述检查不统计跨图只读基底和失败现场。\n')
    if not args.out:
        print(report)
        return
    args.out.mkdir(parents=True, exist_ok=False)
    for name, records in [('graph_totals', rows), ('differences', pairs), ('retention', archives)]:
        if records:
            with (args.out / (name + '.csv')).open('x', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fieldnames=records[0], lineterminator='\n')
                writer.writeheader()
                writer.writerows(records)
    (args.out / 'README.md').write_text(report, encoding='utf-8')


if __name__ == '__main__':
    main()
