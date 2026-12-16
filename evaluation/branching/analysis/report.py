"""Pair exactly one accepted receipt per system. Retain a separate infrastructure ledger."""
from collections import defaultdict
from math import isfinite

from evaluation.rollout.events import check
from ..cuts import cut_rows
from ..graphs import CELLS, as_csv, read
from ..matrix import validate_history

COSTS = ('peak_gib', 'gib_s', 'elapsed_s')
DETAIL = ('create_sum_s', 'executable_ready_sum_s', 'io_bytes', 'passed', 'verified')


def pairs(rows):
    groups = defaultdict(dict)
    for r in rows:
        key = r['task_id'], r['strategy'], r['events_sha256']
        group = groups[key]
        check(r['variant'] in 'ASC' and r['variant'] not in group
              and r['status'] == 'PASS' and r['cleanup_verified'], 'duplicate or rejected result')
        check(all(isfinite(r[k]) and r[k] > 0 for k in COSTS), 'invalid metric')
        group[r['variant']] = r
    result = []
    for (task, strategy, sha), group in groups.items():
        if len(group) != 3:
            continue
        def same(key):
            return len({r[key] for r in group.values()}) == 1
        check(all(same(key) for key in ('batch', 'host_id', 'scenario', 'selection_sha256', 'verified',
                                         'snapshots', 'physical_restores', 'tools', 'image_digest')),
              'unpaired host, graph, decisions or terminal counts')
        row = dict(scenario=group['A']['scenario'], task_id=task, strategy=strategy, events_sha256=sha,
                   order=''.join(group), shared_feedback_equal=same('shared_feedback_sha256'),
                   decision_equal=same('selection_sha256'), rewards_equal=same('rewards'),
                   verifiers_equal=same('verifiers'), snapshots=group['C']['snapshots'],
                   restores=group['C']['physical_restores'])
        for field in COSTS + DETAIL:
            for variant in 'ASC':
                row[variant+'_'+field] = group[variant][field]
            if field in COSTS:
                for base in 'AS':
                    row['saving_vs_'+base+'_'+field] = 1 - group['C'][field] / group[base][field]
        result.append(row)
    return result


def render(plan, metrics, comparisons, failures):
    lines = ['# 四路搜索整图回放', '',
             f"已冻结 {len(plan['graphs'])} 张图，完成 {len(metrics)} 次经审计的回放，"
             f"其中 {len(comparisons)} 张图有完整三方配对。系统失败尝试 {len(failures)} 次。",
             '每个系统每图一次。节省率按 1 − C / 参照值计算，负数表示成本增加。'
             '终验未通过的任务保留在分母。峰值取宿主 cgroup 的 memory.peak，积分用 memory.current 梯形积分。','',
             '| 图 | 系统 | 峰值 GiB | 积分 GiB·s | 墙钟 s | 保存合计 s | 恢复至可执行合计 s | 总 I/O GiB | 终验 |',
             '|---|---|---:|---:|---:|---:|---:|---:|---:|']
    for r in metrics:
        lines.append(f"| {r['scenario']} | {r['variant']} | {r['peak_gib']:.3f} | {r['gib_s']:.2f} | "
                     f"{r['elapsed_s']:.2f} | {r['create_sum_s']:.3f} | {r['executable_ready_sum_s']:.3f} | "
                     f"{r['io_bytes']/2**30:.3f} | {r['passed']}/{r['verified']} |")
    lines += ['', '恢复时间是各次物理恢复之和。并发时段会重叠，不能直接与墙钟相加。', '',
              '| 图 | 参照 | 峰值节省 | 积分节省 | 墙钟节省 | 共享反馈一致 | 各路终验一致 |',
              '|---|---|---:|---:|---:|---|---|']
    for p in comparisons:
        for base in 'SA':
            costs = ' | '.join(f"{p['saving_vs_'+base+'_'+key]:+.2%}" for key in COSTS)
            lines.append(f"| {p['scenario']} | {base} | {costs} | "
                         f"{'是' if p['shared_feedback_equal'] else '有差异'} | "
                         f"{'是' if p['verifiers_equal'] else '有差异'} |")
    lines.extend(['', '## 覆盖与分叉位置', ''])
    for g in plan['graphs']:
        found = '、'.join(g['qualified_cuts']) or '无'
        lines.append(f"- {g['scenario']} 保存 {g['snapshots']} 次，物理恢复 {g['restores']} 次，"
                     f"终止 {g['terminal_paths']} 路。符合两路实读的切点为 {found}。")
    missing = [name for name in plan['missing'] if name in CELLS]
    if missing:
        lines += ['', '缺少冻结图的组合为 ' + '、'.join(missing) + '。']
    elif {g['scenario'] for g in plan['graphs']} == set(CELLS):
        lines += ['', 'PDF.js 和 Cython 均已覆盖三种策略。历史清单中范围外的占位不计入覆盖率。']
    pending = [g['scenario'] for g in plan['graphs'] if g['scenario'] not in {p['scenario'] for p in comparisons}]
    if pending:
        lines += ['', '未完成三方配对的图为 ' + '、'.join(pending) + '。']
    lines += ['', 'S 与 C 的差额包含增量映射和主动交接。A 与 C 的差额还包含软件栈差异。'
              '同一产物被后继使用并不能证明它占用了多份物理页，快照中的热页也可能通过 RAM CoW 共享。', '']
    return '\n'.join(lines)


def publish(root, manifest, plan, campaigns):
    metrics, failures = validate_history(root, manifest, plan, campaigns)
    comparisons = pairs(metrics)
    cuts = []
    for row in metrics:
        for cut in cut_rows(read(root / row['receipt'])):
            cuts.append(dict(scenario=row['scenario'], task_id=row['task_id'], strategy=row['strategy'], **cut))
    check(len(cuts) == sum(r['snapshots'] for r in metrics), 'missing cut details')
    files = {'failures.csv': as_csv(failures, ['scenario','variant','attempt','phase','run_id','reason','receipt']),
             'results.md': render(plan, metrics, comparisons, failures).encode()}
    for name, table in [('metrics', metrics), ('cuts', cuts), ('pairs', comparisons)]:
        if table:
            files[name+'.csv'] = as_csv(table)
    for name, content in files.items():
        tmp = root/('.'+name+'.tmp')
        tmp.write_bytes(content)
        tmp.replace(root/name)
    print('audited', len(metrics), 'runs,', len(cuts), 'saves,', len(comparisons), 'triples,',
          len(failures), 'failed attempts', flush=True)
