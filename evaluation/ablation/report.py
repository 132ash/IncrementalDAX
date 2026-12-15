"""Export the four-way experiment after the complete audit, without running VMs."""
import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import re
from statistics import fmean, median
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from evaluation.rollout.backends import VARIANTS
from evaluation.rollout.events import check
from .analysis.fork_timing import DEFAULT_BATCH, export as fork_rows
from .analysis.guest_report import damon_rows
from .analysis.storage_report import storage_rows
from .audit import audit_batch, write_csv
from .plan import ARTIFACTS, schedule

REPO = ARTIFACTS.parents[1]
DOCS = REPO / 'docs/evaluation/results'
CONTRASTS = (('A', 'C'), ('S', 'C'), ('A', 'A-drop'))
PUBLIC = ('FAIR-RESULTS.md', 'fair-metrics.csv', 'fair-cuts.csv', 'fair-guests.csv',
          'fair-storage.csv', 'fair-builds.json')
METRICS = ('elapsed_s', 'peak_gib', 'gib_s')
STAGES = ('start', 'tool', 'snapshot', 'fork', 'verify', 'retire', 'release', 'pause', 'other')


def label(name):
    task, policy = name.split('-')
    return {'hf': 'HF', 'c4': 'C4', 'xarray': 'Xarray'}[task] + ' ' + (
        'TVCache' if policy == 'tvcache' else policy.upper())


def average(rows):
    values = {k: fmean(r[k] for r in rows) for k in rows[0]
              if k not in ('sequence', 'round', 'attempt', 'pair') and all(type(r[k]) in (int, float) for r in rows)}
    values['paths_per_h'] = 14400 / values['elapsed_s']
    return values


def savings(before, after):
    result = {k: 1 - after[k] / before[k] for k in METRICS}
    result['paths_per_h'] = after['paths_per_h'] / before['paths_per_h'] - 1
    return result


def summarize(rows):
    by_scenario = defaultdict(lambda: defaultdict(list))
    for r in rows:
        by_scenario[r['scenario']][r['variant']].append(r)
    cases = {}
    for p in schedule():
        name = p['scenario']
        data = by_scenario[name]
        check(all([r['round'] for r in data[v]] == [1, 2] for v in VARIANTS), 'missing paired rounds')
        means = {v: average(data[v]) for v in VARIANTS}
        pairs = {b + '/' + a: savings(means[a], means[b]) for a, b in CONTRASTS}
        cases[name] = dict(means=means, comparisons=pairs)
    sums = {v: {k: sum(r[k] for r in rows if r['variant'] == v) for k in
                ('completed', 'verified', 'passed', 'tools', 'feedback_diffs', 'guest_drops')} for v in VARIANTS}
    return dict(batch=rows[0]['batch'], status='PASS', runs=len(rows), totals=sums, cases=cases)


def headline(summary):
    main = [c['comparisons']['C/A'] for c in summary['cases'].values()]
    peak, area, wall = [median(r[k] for r in main) for k in ('peak_gib', 'gib_s', 'elapsed_s')]
    faster = sum(r['elapsed_s'] > 0 for r in main)
    forked = [c['comparisons']['C/S'] for n, c in summary['cases'].items() if not n.endswith('-grpo')]
    changes = '、'.join(percent(median(r[k] for r in forked)) for k in ('peak_gib', 'gib_s', 'elapsed_s'))
    return (f'九个场景中，完整 IDAX 相对锁定版 AgentENV 的宿主峰值内存、内存积分和墙钟节省率中位数'
            f'分别为 {peak:.1%}、{area:.1%} 和 {wall:.1%}，其中 {faster} 个场景的平均墙钟缩短。'
            f'在六个有快照的场景中，完整 IDAX 相对 Static-DAX 的三项节省率中位数分别为 {changes}。')


def percent(value):
    return f'{value:+.3%}' if 0 < abs(value) < .0005 else f'{value:+.1%}'


def table(headings, data, left=1):
    yield '| ' + ' | '.join(headings) + ' |'
    yield '| ' + ' | '.join(['---'] * left + ['---:'] * (len(headings) - left)) + ' |'
    for row in data:
        check(len(row) == len(headings), 'wrong table width')
        yield '| ' + ' | '.join(map(str, row)) + ' |'
    yield ''


def _control(cases, rows):
    yield '## 无分叉对照'
    yield ''
    yield ('GRPO 四路各自冷启动，没有保存或恢复。A-drop 没有发出清理请求，S 与 C 都没有增量可映射。'
           '下表是同一软件栈在未触发干预时的节省率，每项按峰值、内存积分、墙钟排列。'
           '四组的镜像零驻留均已核验，同栈构建相同，S 与 C 的独立基底已校验。第二轮反序，未按 GRPO 差值校正其他场景。')
    yield ''
    keys = ('peak_gib', 'gib_s', 'elapsed_s')
    yield from table(['场景', 'A → A-drop', 'S → C'], (
        [label(n), *(' / '.join(percent(c['comparisons'][p][k]) for k in keys) for p in ('A-drop/A', 'C/S'))]
        for n, c in cases.items() if n.endswith('grpo')))
    yield ('以下选择各同栈对照中峰值差异比例最大的 GRPO 场景。按轮次列出首次采到最大'
           ' `memory.current` 时的匿名页、文件页与并发事件。时间相对图启动，容量单位为 GiB。'
           '采样时刻和分支进度可能不同，不能从这些观测推断差异的具体原因。')
    yield ''
    selected = []
    for first, second in (('S', 'C'), ('A', 'A-drop')):
        key = second + '/' + first
        scene = max((n for n in cases if n.endswith('grpo')),
                    key=lambda n: abs(cases[n]['comparisons'][key]['peak_gib']))
        selected.extend(r for r in rows if r['scenario'] == scene and r['variant'] in (first, second))
    yield from table(['场景', '组', '轮次', '执行序号', '内核峰值', '采样时刻 s', '匿名页', '文件页', '并发事件'], (
        [label(r['scenario']), r['variant'], r['round'], r['sequence'],
         *(f"{r[k]:.3f}" for k in ('peak_gib', 'sample_elapsed_s', 'sample_anon_gib', 'sample_file_gib')),
         r['sample_events'].replace('|', '、') or '无'] for r in selected), 2)


def _cuts(cuts, cases):
    yield '## 切点与后继访问'
    yield ''
    yield ('S 和 C 都封存原写层、复用只读来源并分配新的活动写层。两组在保存和恢复时的整层私有正文复制均为 0 B。'
           'S 只允许 guest 映射初始基底，交接安装页数全部为 0。C 还允许增量映射和主动交接。'
           '这两项一起变化，无法从本轮拆分各自贡献。')
    yield ''
    yield ('12 个切点中有 3 个在权重复制后。其余 9 个早于任务首次主要写入，仍可能含系统和工具写入。'
           '新增有效数据按该 VM 上一个根版本之后新出现的来源计算，包含后台写入。'
           '首读量取直接子路首条工具期间的根盘读请求之和，可能含预读和后台流量。'
           '下表数据量为两轮平均 MiB，安装页数为两轮各自实测。交接扫描可以覆盖既有来源，'
           '安装次数不等于新增有效页数，不能换算为节省的内存。')
    yield ''
    grouped = defaultdict(lambda: defaultdict(list))
    for row in cuts:
        grouped[row['scenario'], row['cut']][row['variant']].append(row)

    def sizes(c):
        for v in ('S', 'C'):
            yield f"{fmean(r['new_source_live_bytes'] for r in c[v])/2**20:.3f}"
        yield ' / '.join(str(r['installed_pages']) for r in c['C'])
        for v in ('S', 'C'):
            yield f"{fmean(sum(map(int, r['first_tool_root_read_bytes'].split('|'))) for r in c[v])/2**20:.2f}"

    yield from table(['场景', '切点', '主写入', 'S 新增', 'C 新增', 'C 安装页', 'S 首读', 'C 首读'], (
        [label(n), cut, '写前' if c['S'][0]['before_task_write'] else '写后', *sizes(c)]
        for (n, cut), c in grouped.items()), 3)
    yield ('HF BPO 的主干终验并退出后，三路恢复使用同一份已复制权重。HF TVCache 在 `r1@2` 分成两棵子树，'
           '两次独立复制的权重属于不同版本。`r1@6` 与 `r2@5` 各自只向本子树后继传递该版本。'
           'C4 创建 `pyproject.toml` 和 Xarray 第一次成功修改源码均在各自所有切点之后。')
    yield ''
    yield ('下表列出 HF 有相同版本可继承的切点。重叠秒数按第一轮 / 第二轮列出，取继续运行的父路与直接子路中，'
           '至少两路同时处于同一权重版本的相关工具或终验窗口的时长。窗口包括启动、等待和检查开销，'
           '仅反映潜在复用机会。失败的就绪探测单列在[切点明细](fair-cuts.csv)，没有计入重叠。'
           '无法据此确定文件的实际读时刻、页驻留或跨 VM 物理页共享。')
    yield ''
    yield from table(['场景', '切点', *VARIANTS], (
        [label(n), cut, *(' / '.join(f"{r['hf_same_version_overlap_ns']/1e9:.3f}" for r in c[v])
                          for v in VARIANTS)]
        for (n, cut), c in grouped.items() if not c['S'][0]['before_task_write']), 2)
    for name in ('hf-bpo', 'hf-tvcache'):
        m = cases[name]['means']
        s, c = m['S'], m['C']
        yield (f"{label(name)} 中，C 相对 S 的峰值变化 {c['peak_gib'] - s['peak_gib']:+.3f} GiB，"
               f"内存积分变化 {c['gib_s'] - s['gib_s']:+.2f} GiB·s，"
               f"三路恢复至可执行的累计时间变化 {c['executable_ready_sum_s'] - s['executable_ready_sum_s']:+.3f} s，"
               f"整图墙钟变化 {c['elapsed_s'] - s['elapsed_s']:+.2f} s。")
        yield ''
    yield ('为核对 HF 的峰值差异，下表取每次回放中 `memory.current` 首次达到采样最大值时的'
           ' `memory.stat`，再求两轮均值，单位为 GiB。采样可能错过内核记录的峰值。'
           '文件项也包含 RAM 快照等后备，不能据此分离权重文件的贡献。')
    yield ''
    yield from table(['场景', '组', '内核峰值', '采样最大值', '匿名页', '文件页', '内核内存'], (
        [label(n), v, *(f"{m[k]:.3f}" for k in ('peak_gib', 'sample_current_gib', 'sample_anon_gib',
                                               'sample_file_gib', 'sample_kernel_gib'))]
        for n, case in cases.items() if n.startswith('hf-') for v, m in case['means'].items()), 2)


def _evidence(manifest, guests, storage, rows):
    yield '## 构建与公平性核验'
    yield ''
    yield ('[构建清单](fair-builds.json)保留构建命令、提交、实际路径、文件 SHA-256、基底校验值及各任务启动参数。'
           'A 和 A-drop 的上游工具盘由锁定的 OCI 层生成，只读挂载 ext4，预制时核对文件内容、链接、权限及版本。'
           'S 和 C 共用同一内核、Firecracker、工具盘和服务构建。')
    yield ''
    builds = manifest['builds']
    yield from table(['组', 'AgentENV 提交', 'Firecracker', 'guest 内核', '工具盘', 'envd', '构建摘要'], (
        [name, b['sources']['agentenv']['commit'][:12],
         b['assets']['firecracker']['version'] if key == 'upstream' else b['sources']['firecracker']['commit'][:12],
         b['expected_release_prefix'], b['tools_version'], b['envd_version'], b['build_id'][:12]]
        for name, key in [('A、A-drop', 'upstream'), ('S、C', 'integrated')] for b in [builds[key]]), 7)
    yield ('四组每次冷启动和终验均读回 13 项参数，包括页报告阶数与监控区间。监控起点均为 4,096 B，'
           '终点在 HF、C4 为 9,663,676,416 B，在 Xarray 为 2,147,483,648 B。恢复时关联保存的冷根回执，'
           '到终验再读取 guest。各分支计数相对冷根的增量含共同前缀，不能跨路相加。')
    yield ''
    yield from table(['组', '冷根', '终验复核', '其中恢复', '参数匹配', '工作线程运行', '页报告开启', '回收字节可观测的终验'], (
        [v, sum(g['phase'] == 'cold' for g in selected), len(final), sum(g['restored'] for g in final),
         len(selected), sum(g['kdamond_pid'] > 0 for g in selected), sum(g['free_page_reporting'] for g in selected),
         sum(g['delta_from_cold.bytes_reclaimed_regions'] != 'unobserved' for g in final)]
        for v in VARIANTS for selected in [[g for g in guests if g['variant'] == v]]
        for final in [[g for g in selected if g['phase'] == 'final']]))
    yield ('下表是终验时 DAMON 回收字节计数相对冷根的增量。每格列出可观测增量的中位数（MiB），'
           '括号内为正增量路数 / 可观测路数。相同参数下可回收的普通文件页数量仍有差别。'
           '零增量保留在中位数内，未观测项留在[逐路核验表](fair-guests.csv)中。')
    yield ''

    def reclaimed(name, variant):
        deltas = [g['delta_from_cold.bytes_reclaimed_regions'] for g in guests
                  if g['phase'] == 'final' and g['scenario'] == name and g['variant'] == variant]
        measured = [d for d in deltas if d != 'unobserved']
        if not measured:
            return '未观测'
        return f"{median(measured)/2**20:.2f} ({sum(d > 0 for d in measured)}/{len(measured)})"

    yield from table(['场景', *VARIANTS], (
        [label(p['scenario']), *(reclaimed(p['scenario'], v) for v in VARIANTS)] for p in schedule()))
    yield ('按活动根盘配置枚举所有正文来源，以设备号及 inode 匹配所属存储进程的文件描述符。'
           '每次统计匹配该根盘来源的全部 FD，同一 inode 在共享 daemon 上可能打开多次，也可能在不同 VM 或阶段重复观测。'
           'Firecracker 盘参数和存储后端文件标志分开核对，'
           '结论仅覆盖这些时点的根盘正文，不外推至 RAM 快照、索引、工具盘和扩容路径。')
    yield ''
    yield from table(['组', '启动', '保存后', '恢复后', 'VMM direct', 'VMM cache', '读层 FD', '写层 FD', 'O_DIRECT 合计'], (
        [v, *(sum(r['kind'] == phase for r in group) for phase in ('START', 'SNAPSHOT', 'FORK')),
         *(', '.join(sorted({str(r[k]) for r in group})) for k in ('vmm_direct', 'vmm_cache')),
         *(sum(r[k] for r in group) for k in ('lower_fds', 'upper_fds', 'direct_fds'))]
        for v in VARIANTS for group in [[r for r in storage if r['variant'] == v]]))
    yield ('隔离检查在 guest 根盘创建随机标记，终验时先核对继承内容，再覆写本路标记并回读。'
           '另核对 S、C 根代次、活动写层身份及 guest 提交确认。这些证据覆盖实测执行顺序，未穷举并发写入时序。'
           '下表分别列出冻结窗口写入、根索引写入及压实的累计字节数。')
    yield ''
    yield from table(['组', '冻结时写入 B', '根索引写入 B', '压实读 B', '压实复制 B', '整层复制 B'], (
        [v, *(sum(r[k] for r in group) for k in ('freeze_write_bytes', 'index_write_bytes',
                                                 'compact_read_bytes', 'compact_copy_bytes')),
         sum(r['snapshot_copy_bytes'] + r['fork_copy_bytes'] for r in group)]
        for v in ('S', 'C') for group in [[r for r in rows if r['variant'] == v]]))
    if not any(r['compact_read_bytes'] or r['compact_copy_bytes'] for r in rows):
        yield '本批没有观测到 S 或 C 的压实读写，无法用这批实测验证压实后路径的表现。'
        yield ''


def failures(root):
    for p in schedule():
        name = p['scenario']
        attempts = json.loads((root / name / 'matrix.json').read_text())['attempts']
        for i, a in enumerate(attempts):
            if a['status'] != 'PASS':
                reason = attempts[i+1]['retry_reason'].replace('|', '/').replace('\n', ' ')
                yield name, a['case']['variant'], a['attempt'], a['result'].get('failure_phase', 'rollout'), reason


def feedback_breakdown(root, rows):
    fields = ('stdout_visible', 'stderr_visible', 'shell_state_id', 'model feedback')
    by_task = defaultdict(Counter)
    for row in rows:
        if row['feedback_diffs']:
            events = json.loads((root / row['receipt']).read_text())['events']
            for e in events:
                if e['kind'] == 'TOOL' and e['strict_match'] is False:
                    counts = by_task[row['scenario']]
                    counts['events'] += 1
                    counts.update(e['different'])
    for name, counts in by_task.items():
        yield [label(name), counts['events'], *(counts[k] for k in fields)]


def control_detail(root, rows):
    """Find the largest wall difference between repeated negative controls."""
    groups = defaultdict(list)
    for row in rows:
        if row['scenario'].endswith('-grpo'):
            groups[row['scenario'], row['variant']].append(row)
    a, b = max(groups.values(), key=lambda pair: abs(pair[0]['elapsed_s'] - pair[1]['elapsed_s']))
    samples, reads, reclaimed = [], [], []
    for run in (a, b):
        events = json.loads((root / run['receipt']).read_text())['events']
        samples.append({e['event_id']: e for e in events})
        reads.append(f"{run['read_bytes']/2**30:.2f}")
        deltas = [e['guest_capabilities']['damon_delta_from_cold']['bytes_reclaimed_regions']
                  for e in events if e['kind'] == 'VERIFY']
        reclaimed.append(f"{median(deltas)/2**20:.1f}" if None not in deltas else '未完整观测')
    event = max(samples[0], key=lambda i: abs(samples[0][i]['elapsed_ns'] - samples[1][i]['elapsed_ns']))
    x, y = (s[event] for s in samples)
    return (f"GRPO 同一配置两轮的最大墙钟差出现在 {label(a['scenario'])} 的 {a['variant']}，"
            f"为 {abs(a['elapsed_s']-b['elapsed_s']):.2f} s。该组耗时变化最大的单个事件为 "
            f"`{event}`（{x['branch_id']}，{x['kind']}），两轮分别为 {x['elapsed_ns']/1e9:.2f} 和 "
            f"{y['elapsed_ns']/1e9:.2f} s。两轮整图读取量为 {' / '.join(reads)} GiB，"
            f"四路 DAMON 回收计数增量的中位数为 {' / '.join(reclaimed)} MiB。"
            "两轮构建、资源与配置一致，顺序相反。并行事件可能互相遮蔽，"
            "未单独测量回收引起的重读，无法只凭这些观测确定墙钟差异的原因。")


def findings(cases):
    branches = [c['means'] for n, c in cases.items() if not n.endswith('grpo')]
    drop = sum(m['A-drop']['elapsed_s'] > m['A']['elapsed_s'] for m in branches)
    peaks = sum(m['A-drop']['peak_gib'] < m['A']['peak_gib'] for m in branches)
    incremental = [savings(m['S'], m['C']) for m in branches]
    faster, peak, area = (sum(d[k] > 0 for d in incremental) for k in METRICS)
    yield (f'六个有快照的场景中，A-drop 比 A 用时更长的有 {drop} 个，峰值更低的有 {peaks} 个。'
           f'与 S 相比，C 在 {peak} 个场景降低了峰值，在 {area} 个场景降低了内存积分，'
           f'在 {faster} 个场景缩短了墙钟。')
    yield ''
    yield from table(['对照', '范围', '峰值节省中位数', '积分节省中位数', '墙钟节省中位数'], (
        [f'{a} → {b}', '全部九个场景' if (a, b) == ('A', 'C') else '六个快照场景',
         *(percent(median(c['comparisons'][b + '/' + a][k] for n, c in cases.items()
                          if (a, b) == ('A', 'C') or not n.endswith('grpo')))
           for k in ('peak_gib', 'gib_s', 'elapsed_s'))]
        for a, b in CONTRASTS), 2)
    peak_savings = {n: case['comparisons']['C/S']['peak_gib'] for n, case in cases.items()}
    before_write = [r for n, r in peak_savings.items() if not n.startswith('hf-') and not n.endswith('grpo')]
    yield (f"有写后分叉的 HF TVCache 和 HF BPO 中，C 相对 S 的峰值节省率分别为 "
           f"{percent(peak_savings['hf-tvcache'])} 和 {percent(peak_savings['hf-bpo'])}。"
           f"仅有写前分叉的四个场景中，这一比率介于 {percent(min(before_write))} 与 "
           f"{percent(max(before_write))} 之间。两类场景还涉及不同任务和并发时序，无法单独分离分叉时机的影响。")
    yield ''
    smaller = [label(n) for n, rate in peak_savings.items() if not n.endswith('grpo')
               and abs(rate) <= abs(peak_savings[n.split('-')[0] + '-grpo'])]
    if smaller:
        yield ('、'.join(smaller) + ' 的 S → C 峰值差异比例按绝对值计，未超过对应任务无分叉时的差异。'
               '这一比较用于提示波动幅度，两轮数据不足以给出可靠的误差范围。')
        yield ''


def render(root, rows, summary, manifest, cuts, guests, storage):
    """The generated report's relative links are for docs/evaluation/results/FAIR-RESULTS.md."""
    batch = summary['batch']
    cases = summary['cases']
    values = [(label(name), v, m) for name, c in cases.items() for v, m in c['means'].items()]
    checkpoints = [(label(n), c['means']) for n, c in cases.items() if not n.endswith('grpo')]
    raw = defaultdict(list)
    for r in rows:
        raw[label(r['scenario']), r['variant']].append(r)

    def pair(task, variant, k, mean):
        x, y = raw[task, variant]
        return f'{x[k]:.2f} / {y[k]:.2f} → {mean[k]:.2f}'

    first = json.loads((root / 'hf-grpo/matrix.json').read_text())['attempts'][0]
    date = datetime.fromtimestamp(first['started_ns'] / 1e9, ZoneInfo('Asia/Shanghai')).date()
    yield f'# 四组消融实测 · 统一 DAMON 和根盘 Direct I/O · {date}'
    yield ''
    yield f"**{headline(summary)}**"
    yield ''
    yield (f"批次 `{batch}` 按[冻结计划](../../../evaluation/ablation/plan.csv)完成 72 次回放。"
           f"共 {sum(r['completed'] for r in rows)} 路完成，{sum(r['passed'] for r in rows)} / 288 路通过终验。"
           "每组只有两次测量，以下比较描述这批冻结图上的表现，无法据此判断统计显著性。")
    yield ''
    yield ('[72 次回放](fair-metrics.csv) · [96 个切点观测](fair-cuts.csv) · [432 次 guest 核验](fair-guests.csv) · [384 次根盘核验](fair-storage.csv) · [四组定义和检查办法](../../../evaluation/ablation/README.md) · '
           '[复查和复现](#复查和复现) · [2026-12-14 自然缓存与迁移排查](../archive/2026-12-14/RESULTS.md)')
    yield ''
    yield from _control(cases, rows)
    yield control_detail(root, rows)
    yield ''
    yield '## 三项对照'
    yield ''
    yield ('A 为锁定版 AgentENV，A-drop 只在快照前增加 guest 同步与文件页回收。S 为 Static-DAX，'
           'C 为完整 IDAX。每项对照以箭头左侧为基准。节省率为 1 减右侧均值与左侧均值之比，负值表示开销增加。'
           '吞吐增幅用右侧吞吐除以左侧吞吐再减 1。')
    yield ''
    yield from findings(cases)
    for base, target in CONTRASTS:
        desc = {('A', 'C'): '整套系统', ('A', 'A-drop'): '快照前清缓存', ('S', 'C'): '增量映射和主动交接'}[base, target]
        yield f'### {base} → {target} · {desc}'
        yield ''
        yield from table(['场景', '墙钟节省', '吞吐增幅', '峰值节省', '积分节省'], (
            [label(n)] + [percent(c['comparisons'][target+'/'+base][k])
                          for k in ('elapsed_s', 'paths_per_h', 'peak_gib', 'gib_s')] for n, c in cases.items()))
    yield ('A → C 同时涉及内核、VMM、工具盘和存储实现。归因主要看 S → C，A → A-drop 只估计额外清理的总影响。'
           '三项差值不能相加，本批没有独立测量 DAMON 或 Direct I/O 的贡献。')
    yield ''
    yield from _cuts(cuts, cases)
    yield '## 两轮原值和均值'
    yield ''
    yield ('各单元格按第一轮 / 第二轮 → 均值列出。先对两次四路墙钟求均值，再以 14,400 除以平均秒数得到路/h。'
           '终验通过数和私有工具反馈差异数合计两轮。')
    yield ''
    yield from table(['场景', '组', '墙钟 s', '峰值 GiB', '积分 GiB·s', '路/h', '通过', '反馈差异'], (
        [t, v, *(pair(t, v, k, m) for k in METRICS), f"{m['paths_per_h']:.1f}",
         f"{sum(r['passed'] for r in raw[t,v])}/8", sum(r['feedback_diffs'] for r in raw[t,v])]
        for t, v, m in values), 2)
    yield '## 计时分解'
    yield ''
    yield ('单位为秒。下表将整张图各路的操作按列累计，再对两轮取均值。启动分为冷启动请求和返回后的准备，'
           '后者含断网检查、`uname`、`mkdir`、初始化、能力和 Shell 就绪检查。'
           '快照只扣实测停留，含清理、创建和调度。纯创建单列。恢复到可执行包含请求和持久 Shell 重连。'
           '回收包括 VM 退出和快照释放。并发分支的累计时间会重叠，不能相加作为墙钟。')
    yield ''
    yield from table(['场景', '组', '启动请求', '启动准备', '工具', '快照', '纯创建', '恢复到可执行', '终验', '回收'], (
        [t, v, *(f"{m[k + '_sum_s']:.3f}" for k in
                 ('start_request', 'start_prepare', 'tool', 'snapshot', 'create', 'executable_ready', 'verify')),
         f"{m['retire_sum_s'] + m['release_sum_s']:.3f}"] for t, v, m in values), 2)
    yield '### 最后完成的依赖链'
    yield ''
    yield ('从每次最后完成的事件沿最晚结束的直接前驱回溯，再对两轮取均值。下表为 C 减 A 的秒数，正值表示用时增加。'
           '恢复含就绪后的检查，其他含调度间隙、其余事件和图尾收尾。两组走到最后的分支可能不同，'
           '各列描述实测构成，无法独立归因。')
    yield ''
    yield from table(['场景', '墙钟差', '启动', '工具', '快照', '恢复', '终验', '回收', '停留', '其他'],
                     (chain_row(label(n), c['means']) for n, c in cases.items()))
    yield '### 整图 I/O 和恢复后的首条工具'
    yield ''
    yield ('整图读写为 cgroup 的 I/O 增量。首工具读写按各恢复分支首条工具窗口内的根盘扇区增量累计，'
           '不含 RAM 快照设备。时间和字节均为两轮均值。GRPO 无恢复，相关列留空。')
    yield ''
    yield from table(['场景', '组', '整图读 MiB', '整图写 MiB', '首工具累计 s', '首工具读 MiB', '首工具写 MiB'], (
        [t, v, f"{m['read_bytes']/2**20:.2f}", f"{m['write_bytes']/2**20:.2f}",
         f"{m['first_fork_tool_sum_s']:.3f}" if m['forks'] else '',
         *(f"{m[k]/2**20:.2f}" if m['forks'] else '' for k in ('first_fork_read_bytes', 'first_fork_write_bytes'))]
        for t, v, m in values), 2)
    yield '## A-drop 的清理与读写'
    yield ''
    yield ('24 次清理中 BPO 6 次、TVCache 18 次。下表前五列时间为每个切点的平均毫秒数。'
           '控制请求包含 guest 同步和回收，间隔指控制返回至发起快照创建。Cached 减少量为同步后减去清理后，'
           '保留有符号差值。残余为清理后的 guest 总量。')
    yield ''
    yield from table(['场景', '控制', '同步', '回收', '间隔', '纯创建', '减少 MiB', '残余 MiB'], (
        [t, *(f"{m['A-drop'][k + '_sum_s'] * 1000 / m['A-drop']['guest_drops']:.3f}"
              for k in ('rpc', 'sync', 'drop', 'gap', 'create')),
         *(f"{m['A-drop'][k] / 1024 / m['A-drop']['guest_drops']:.2f}"
           for k in ('cached_reduction_kib', 'cached_residual_kib'))] for t, m in checkpoints))
    more = sum(pair['A-drop']['first_fork_read_bytes'] > pair['A']['first_fork_read_bytes']
               for _, pair in checkpoints)
    yield f'有 {more} 个快照场景在清理后观察到更高的首工具根盘读量，实际由回收引起的读量未单独测量。'
    yield ''
    yield ('清理动作已通过。仍被映射的页、不可回收的页及清理后重新读入的页可能留下。'
           '同源恢复还可能共用宿主快照后备。未在快照边界和恢复后逐页关联 guest 文件与宿主物理页，'
           '共享残余标为“未验证”。GRPO 无此干预。')
    yield ''
    yield from _evidence(manifest, guests, storage, rows)
    yield '## 执行审计'
    yield ''
    yield from table(['组', '完成', '终验通过', '工具', '私有反馈差异', '清理动作', '共享残余证据'], (
        [v, f"{s['completed']}/72", f"{s['passed']}/{s['verified']}", s['tools'], s['feedback_diffs'],
         '24/24 通过' if v == 'A-drop' else '不适用', '未验证，GRPO 不适用' if v == 'A-drop' else '不适用']
        for v, s in summary['totals'].items()))
    yield ('72 份有效回执对应 72 份独立的镜像零驻留记录，合计 144 个冷根、96 次快照、144 次恢复和 3,920 次工具执行。'
           f"每次检查 {min(r['image_files'] for r in rows)} 至 {max(r['image_files'] for r in rows)} 个唯一文件，"
           f"最后检查至图开始间隔中位数为 {median(r['check_to_start_s'] for r in rows)*1000:.2f} ms，"
           f"最大为 {max(r['check_to_start_s'] for r in rows)*1000:.2f} ms。")
    yield ''
    rejected = list(failures(root))
    if rejected:
        yield '另有以下未通过的尝试，完整错误与重试原因保留在对应场景的 `matrix.json` 中。'
        yield ''
        yield from table(['场景', '组', '尝试编号', '阶段', '重试原因'], rejected, 5)
    else:
        yield '正式批次没有失败重试。'
        yield ''
    yield (f"共享前缀反馈全部一致，{sum(r['feedback_diffs'] for r in rows):,} 次私有工具反馈与采样有差异。"
           '每次核对冻结事件、退出码、信号、超时、共享前缀反馈、快照与分支归属和资源回收。'
           '私有工具反馈变化保留在分母内。回放继续执行冻结命令，不能预测模型看到不同反馈后会如何行动。'
           '任务失败按实际得分计入终验通过率。')
    yield ''
    yield '以下列出出现差异的场景。一次事件可同时改变多个字段，分列不可相加。模型可见反馈由冻结规则计算，回放期间没有调用模型。'
    yield ''
    yield from table(['场景', '变化的工具事件', '标准输出', '标准错误', 'Shell 状态', '模型可见反馈'],
                     feedback_breakdown(root, rows))
    c4 = [r for r in rows if r['scenario'] == 'c4-bpo']
    shell_changes = [[e['event_id'] for e in json.loads((root / r['receipt']).read_text())['events']
                      if 'shell_state_id' in e.get('different', [])] for r in c4]
    if shell_changes[0] and all(x == shell_changes[0] for x in shell_changes):
        ids = '、'.join(f'`{i}`' for i in shell_changes[0])
        yield (f'C4 BPO 八次回放的 Shell 状态差异均出现在 {ids}。'
               '这些是私有分支的工具调用。零等待可能改变后台检查与下一条命令的相对时序，具体原因待验证。')
        yield ''
    yield '## 测量范围'
    yield ''
    yield ('宿主为 `cpu-15`，内核 `6.19.9-idax-asb-host` 带项目 KVM 补丁。四组开启同一套 guest DAMON 参数和页报告。'
           'KSM、VM 池、块设备池和预热均关闭。每台 VM 为 2 vCPU，HF 与 C4 配 8 GiB，Xarray 配 2 GiB。')
    yield ''
    yield ('服务启动和预检结束后，逐文件同步和驱逐 OverlayBD 层、内核、tools、原生基底及预制写层，'
           '按设备和 inode 去重。以有权限的 mincore 逐文件确认 0 B 后开始计时。组内不再驱逐。'
           '四个配置串行，每个场景第二轮反序，保留首次使用和所有长尾。')
    yield ''
    yield ('墙钟从图开始至 VM 和快照回收完成。根 VM 使用 `start --cold`，模型等待为零，保留真实工具等待。'
           '每个成功快照仅对依赖它的下一阶段停留 100 ms，实际时间计入墙钟和积分。'
           '宿主 light 监控标称间隔 100 ms，峰值取 cgroup `memory.peak`，'
           '积分对 `memory.current` 沿单调时钟作梯形积分，包含该组的文件缓存，不能换算成共享物理页。')
    yield ''
    yield '### 正式组的实际前缀'
    yield ''
    yield ('[原始采样与分叉树](../archive/2026-12-14/RESULTS.md#正式组的实际前缀)沿用 24 条轨迹。'
           'GRPO 同时启动四个独立冷根。BPO 使用独立采样，在 r1@2 固定保存，主干终验并回收后再恢复三路。'
           '离线 TVCache 在 GRPO 的实际分歧点保留原路并恢复子路，使用完整轨迹的未来信息，不能外推在线命中率。')
    yield ''
    yield from table(['场景', '第一轮', '第二轮', '工具/次', '快照/次'], (
        [label(p['scenario']), p['round_1_order'].replace('|', ' → '), p['round_2_order'].replace('|', ' → '),
         p['tools'], p['snapshots']] for p in schedule()), 3)
    yield '## 复查和复现'
    yield ''
    yield (f"本机原始回执在 `evaluation/.artifacts/ablation/{batch}/`。"
           "`inputs.json` 固定 v2 构建、预制镜像、九张冻结图及顺序。CSV 的 `receipt` 相对此目录。"
           "每次回放保留镜像验收、配置、事件和宿主时间序列。"
           "从仓库根执行以下命令，使用本机留存的冻结图和原始回执重新审计，逐字节比较报告、CSV 和首页摘要。")
    yield ''
    yield '~~~bash'
    yield f'evaluation/run.sh ablation report --batch {batch} --check-docs'
    yield '~~~'
    yield ''
    yield ('重新实测使用新批次名，详见[实验步骤](../../../evaluation/README.md)和[验收说明](../../../evaluation/ablation/README.md)。'
           '原始日志和镜像保留在实验机，Git 只保存代码和汇总。')
    yield ''


def chain_row(name, means):
    def diff(k):
        return means['C'][k] - means['A'][k]
    times = {stage: diff(f'chain_{stage}_s') for stage in STAGES}
    times['retire'] += times.pop('release')
    return [name, f"{diff('elapsed_s'):+.2f}", *(f'{d:+.2f}' if abs(d) >= .005 else '0.00' for d in times.values())]


def build_record(root, manifest, rows):
    record = {k: manifest[k] for k in ('batch', 'host', 'fair', 'builds', 'base_sha256',
                                        'guest_args', 'damon', 'config_ids', 'campaign_ids')}
    paths = {}
    for row in rows:
        result = json.loads((root / row['receipt']).read_bytes())
        cli = Path(result['evidence']['cli'])
        build = manifest['builds'][result['build_flavor']]
        actual = {k: str(cli.parents[2] / v['path']) for k, v in build['artifacts'].items()}
        check(actual['aenv'] == str(cli) and paths.setdefault(row['variant'], actual) == actual,
              'inconsistent runtime build paths')
    record['artifact_paths'] = paths
    record['prepared_images'] = {task: {backend: item['root'] for backend, item in group.items()}
                                 for task, group in manifest['prepared'].items()}
    return record


def write_detail(path, values):
    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(values[0]), lineterminator='\n')
        writer.writeheader()
        writer.writerows(values)


def export(root, output, *, check_docs=False, artifacts=ARTIFACTS, csv_path=None, summary_path=None):
    manifest = json.loads((root / 'inputs.json').read_bytes())
    check(manifest.get('fair') is True, 'use evaluation.ablation.audit for historical receipts')
    rows = audit_batch(root, artifacts=artifacts)
    guests = damon_rows(root, rows)
    storage = storage_rows(root, rows)
    cuts = fork_rows(root, rows)
    summary = summarize(rows)
    text = '\n'.join(render(root, rows, summary, manifest, cuts, guests, storage))
    lead = headline(summary)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as tmp:
        staging = Path(tmp)
        write_csv(rows, staging / 'fair-metrics.csv')
        write_detail(staging / 'fair-cuts.csv', cuts)
        write_detail(staging / 'fair-guests.csv', guests)
        write_detail(staging / 'fair-storage.csv', storage)
        (staging / 'fair-builds.json').write_text(json.dumps(
            build_record(root, manifest, rows), indent=2, allow_nan=False) + '\n')
        (staging / 'FAIR-RESULTS.md').write_text(text)
        (staging / 'headline.txt').write_text(lead + '\n')
        (staging / 'summary.json').write_text(json.dumps(summary, indent=2, allow_nan=False) + '\n')
        if check_docs:
            for name in PUBLIC:
                check((DOCS / name).read_bytes() == (staging / name).read_bytes(), 'different ' + name)
            for readme in (REPO / 'README.md', REPO / 'docs/README.md'):
                check(lead in readme.read_text(), 'different headline in ' + str(readme))
        destinations = {'fair-metrics.csv': csv_path, 'summary.json': summary_path}
        for f in staging.iterdir():
            f.replace(destinations.get(f.name) or output / f.name)
    print(lead)
    print(f"PASS  {summary['batch']}  {len(rows)} runs  {output}")
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch', default=DEFAULT_BATCH)
    parser.add_argument('--artifacts', type=Path, default=ARTIFACTS, help='root with frozen inputs and ablation/')
    parser.add_argument('--output', type=Path, help='default is the audited batch directory')
    parser.add_argument('--check-docs', action='store_true', help='compare report, CSV and project headline')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', args.batch):
        parser.error('expected a simple batch name')
    root = args.artifacts / 'ablation' / args.batch
    try:
        export(root, args.output or root, check_docs=args.check_docs, artifacts=args.artifacts)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
