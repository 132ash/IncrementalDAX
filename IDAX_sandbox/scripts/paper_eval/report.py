#!/usr/bin/env python3
"""Publish only observed values, with raw samples, medians and explicit scope."""
import csv
from datetime import datetime
import json
from pathlib import Path
import shutil
import statistics as stats
from zoneinfo import ZoneInfo

from run import ROOT, RESULTS, CELLS

MIB = 1 << 20
LABELS = {
    'physical_mib': '物理 PFN 并集采样最大值 (MiB)',
    'file_cache_mib': '文件缓存 PFN 并集采样最大值 (MiB)',
    'cgroup_peak_mib': 'cgroup memory.peak (MiB)',
    'memory_gib_s': 'cgroup 内存时间积分 (GiB·s)',
    'start_ms': '冷启动 start (ms)', 'snapshot_ms': 'repository snapshot 总耗时 (ms)',
    'snapshot_pause_ms': 'snapshot pause (ms)', 'snapshot_prepare_ms': 'snapshot 准备 (ms)',
    'snapshot_handoff_ms': 'snapshot 交接 (ms)', 'snapshot_save_ms': 'snapshot save (ms)',
    'early_fork_ms': 'early fork 三子就绪 (ms)', 'late_fork_ms': 'late fork 三子就绪 (ms)',
    'tool_wall_s': '工具累计墙钟 (s)', 'tool_cpu_s': '工具 CPU (s)',
}


def read(path):
    return json.loads(path.read_text())


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def csv_write(path, rows):
    columns = list(dict.fromkeys(k for row in rows for k in row))
    with path.open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader(); writer.writerows(rows)


def flatten(experiment, cell, report, row, raw):
    result = dict(experiment=experiment, cell=cell, task=report['task'], round=row['round'],
                  mode=row['mode'], variant=row.get('variant', row['mode']),
                  concurrency=row.get('concurrent_sandboxes', 3 if experiment == 'E3' else 4),
                  row_type='run', generation='', passed=row['passed'], raw=str(raw.relative_to(ROOT)))
    for source, target, scale in [
        ('physical_union_bytes', 'physical_mib', MIB), ('file_cache_union_bytes', 'file_cache_mib', MIB),
        ('cgroup_memory_peak_bytes', 'cgroup_peak_mib', MIB),
        ('cgroup_memory_integral_gib_s', 'memory_gib_s', 1), ('memory_integral_duration_s', 'memory_interval_s', 1),
        ('start_ns', 'start_ms', 1e6), ('snapshot_ns', 'snapshot_ms', 1e6),
        ('tool_wall_seconds', 'tool_wall_s', 1), ('tool_cpu_seconds', 'tool_cpu_s', 1),
        ('tool_command_count', 'command_count', 1)]:
        if experiment == 'E3' and target in ('tool_wall_s', 'tool_cpu_s', 'command_count'):
            continue
        if source in row:
            result[target] = row[source] / scale
    captures = row.get('capture_timings', [])
    snapshot = next((r for r in captures if r.get('operation') == 'repository-snapshot'), None)
    if snapshot:
        for source, target in [('capture_ns', 'snapshot_capture_ms'), ('pause_ns', 'snapshot_pause_ms'),
                               ('prepare_ns', 'snapshot_prepare_ms'), ('save_ns', 'snapshot_save_ms')]:
            result[target] = snapshot[source] / 1e6
        result['snapshot_handoff_ms'] = (snapshot.get('idax') or {}).get('handoff_ns', 0) / 1e6
        if 'ram_layer_logical_bytes' in snapshot:
            result['ram_delta_mib'] = snapshot['ram_layer_logical_bytes'] / MIB
            result['ram_delta_allocated_mib'] = snapshot['ram_layer_allocated_bytes'] / MIB
        if 'ram_export' in snapshot:
            result['ram_zero_pages'] = snapshot['ram_export']['zero_pages']
            result['ram_detected_zero_pages'] = snapshot['ram_export'].get('detected_zero_pages', '')
    forks = row.get('fork_ns', [])
    if len(forks) == 2 and experiment == 'E1':
        result.update(early_fork_ms=forks[0] / 1e6, late_fork_ms=forks[1] / 1e6)
    elif len(forks) == 1:
        result['fork_ms'] = forks[0] / 1e6
    if 'sharing' in row:
        result.update(incremental_file_union_mib=row['sharing']['file_pfn_union_bytes'] / MIB,
                      shared_pages=row['sharing']['fully_shared_pages'],
                      pages_per_child=row['sharing']['pages_per_child'],
                      ordinary_ram_pages_total=sum(row['sharing']['ordinary_ram_pages_per_child']),
                      child_first_touch_median_ms=stats.median(row['sharing']['first_touch_ns']) / 1e6)
    ready = next((o for o in row['observations'] if o['stage'] == 'fork-ready'), None)
    if ready:
        result.update(fork_ready_physical_mib=ready['physical_union_bytes'] / MIB,
                      fork_ready_file_cache_mib=ready['file_cache_union_bytes'] / MIB)
    if experiment == 'E3':
        result.update(gc_enabled=row['gc_enabled'], final_gc_pending=row.get('final_gc_unreclaimed_candidates', ''),
                      disk_before_start_mib=row['disk_before_start']['total_allocated_bytes'] / MIB,
                      disk_after_destroy_mib=row['disk_after_destroy']['total_allocated_bytes'] / MIB,
                      disk_after_gc_mib=row['disk_after_gc']['total_allocated_bytes'] / MIB,
                      gc_pass_count=len(row['gc_passes']),
                      gc_collected=sum(r['collected'] for r in row['gc_passes']),
                      gc_freed_mib=sum(r['freed_bytes'] for r in row['gc_passes']) / MIB)
        drain = row.get('final_drain_outside_measurement')
        if drain:
            result.update(final_drain_collected=sum(r['collected'] for r in drain['passes']),
                          final_drain_freed_mib=sum(r['freed_bytes'] for r in drain['passes']) / MIB)
    return result


def compact_report(pointer, full, directory):
    compact = {k: v for k, v in pointer.items() if k != 'runs'}
    compact['runs'] = []
    for row in full['runs']:
        item = {k: v for k, v in row.items() if k not in ('actions', 'observations', 'gc_passes')}
        item['body_direct_io_verified'] = bool(row['observations']) and all(
            o['body_io_fds'] and all(fd['direct'] for fd in o['body_io_fds']) for o in row['observations'])
        item['observations'] = [{k: v for k, v in o.items() if k not in ('files', 'processes', 'body_io_fds')}
                                for o in row['observations']]
        item['action_exit_vectors'] = [dict(branch=a['branch'], segment=a['segment'],
                                          codes=[s['exit_code'] for s in a['actions']]) for a in row['actions']]
        if 'gc_passes' in row:
            item['gc_pass_summary'] = dict(count=len(row['gc_passes']),
                collected=sum(r['collected'] for r in row['gc_passes']),
                freed_bytes=sum(r['freed_bytes'] for r in row['gc_passes']),
                gc_ns=[r['gc_ns'] for r in row['gc_passes']],
                final=row['gc_passes'][-1] if row['gc_passes'] else None)
        compact['runs'].append(item)
    save(directory / 'p4-lab.json', compact)


def sample_display(values):
    return ' / '.join(f'{v:.2f}' for v in values) + f' → **{stats.median(values):.2f}** [{min(values):.2f}, {max(values):.2f}]'


def coverage_checklist(checklist):
    """Separate execution acceptance from the scientific claims it can support."""
    def measured(experiment):
        rows = [r for r in checklist if r['experiment'] == experiment]
        return '已测' if rows and all(r['status'] == 'PASS' for r in rows) else '待完成'
    rows = []
    def add(question, requirement, status, evidence, boundary):
        rows.append(dict(question=question, requirement=requirement, status=status, evidence=evidence, boundary=boundary))
    add('EQ1', '三仓库、每侧三轮、4 并发七分支', measured('E1'), 'experiment_checklist.csv', '三个冻结任务；不外推所有仓库')
    add('EQ1', 'PFN/文件缓存/cgroup peak/内存积分', measured('E1'), 'paper_eval_summary.csv; memory_stages.csv', 'PFN 为阶段采样最大值；积分包含测量开销')
    add('EQ1', 'start/snapshot 分解/early 与 late fork/工具墙钟与 CPU', measured('E1'), 'paper_eval_report.md#2-e1三仓库端到端结果', 'early fork 未获加速；工具 CPU 不等于全宿主 CPU')
    add('EQ1', '补丁、退出向量与 pytest/Jest 一致性', measured('E1'), 'run_checklist.csv; task-output/', '比较两侧同分支；不代表全部候选修复通过测试')
    add('EQ2', '1/4/7 并发内存、fork 与工具执行开销', measured('E2'), 'paper_eval_summary.csv; scaling.csv', '各 VM 执行同一主干余下工作；N=1 无 fork')
    add('EQ2', '相邻并发点边际物理内存', measured('E2'), 'scaling.csv', 'ΔPFN/ΔVM；两轮中位数')
    add('EQ2', '实测最大单机沙箱密度', '未测', 'paper_eval_report.md#3-e2并发扩展性', '本计划的 1/4/7 点不是饱和实验；仅报告同并发内存比')
    add('EQ3', '6 代、每代 32 MiB、off/on 各两轮', measured('E3'), 'paper_eval_summary.csv', 'snapshot 是 fork 内部 capture；GC 是 image-cache collector')
    add('EQ3', '每代磁盘/PFN、capture 开销、首末代完整共享', measured('E3'), 'paper_eval_summary.csv; evidence/e3/', '文件按 inode 去重计 st_blocks；16 MiB 热点的每一页验证')
    add('EQ3', '最终 GC 积压及销毁残留', '部分覆盖' if measured('E3') == '已测' else '待完成', 'e3/generations/results/p4-lab.json', '零可回收候选只涵盖 image-cache；off 的最终 drain 在计时外')
    add('EQ3', 'native 历史来源回收与长期空间有界', '未覆盖', 'paper_eval_report.md#4-e3多代演化与-gc', '需接入 native roots/FD pins/快照保留释放生命周期后补跑；六代结果不能证明长期无泄漏')
    add('EQ4', 'zeroed RAM 导出 on/off', measured('E4'), 'e4/ablations/results/p4-lab.json', 'off 按普通 RAM 导出零覆盖；比较实际增量文件和恢复 PFN')
    add('EQ4', '跳过交接 vs 完整增量共享', measured('E4'), 'evidence/e4/; paper_eval_summary.csv', '人工 32 MiB 新文件；普通 RAM 仍有 PFN 共享；首访计时含 probe RPC')
    add('EQ4', 'M1.5 重连/预填、Round 2/3', '复用历史证据', '../../improvements/M1.5_fork/experiment/report.md; ../../../idaxfs/improvement/round3/idax_round3_optimization_report.md', '不合并本批样本；Round 3 对应 73.09%')
    add('EQ4', 'Round 1 查询旁路', '复用历史结论', '../../../idaxfs/improvement/IDAX-next/idax_root_cause_and_optimization_plan.md', '所引为历史归因总结，不是新增测量')
    add('EQ4', 'Round 4 Single-Flight −99%', '无可引用证据', '../../../docs/sandbox/idax_firecracker_agentenv_m1_plan.md', '本工作树无对应数据，且 M1 明确未移植；不用于当前收益')
    validation = read(RESULTS / 'validation.json') if (RESULTS / 'validation.json').exists() else {}
    add('验收', '统一控制变量、清理、文件大小、Git 历史检查', 'PASS' if validation.get('passed') else '待最终验收', 'validation.json; cleanup.json', 'SHA/产物哈希不作为门禁；失败预跑整批独立保留')
    csv_write(RESULTS / 'coverage_checklist.csv', rows)


def main():
    RESULTS.mkdir(parents=True, exist_ok=True)
    flat = []; checklist = []; completed = []; stages = []; run_checks = []
    for experiment, cell, script in CELLS:
        directory = RESULTS / experiment.lower() / cell / 'results'
        path = directory / 'p4-lab.json'
        entry = dict(experiment=experiment, cell=cell, status='PENDING', runs=0,
                     entrypoint='IDAX_sandbox/scripts/paper_eval/' + script,
                     evidence=str(path.relative_to(RESULTS)))
        if path.exists():
            pointer = read(path); full_path = ROOT / pointer['run'] / 'result.json'; full = read(full_path)
            entry.update(status='PASS' if full['passed'] else 'FAIL', runs=len(full['runs']))
            compact_report(pointer, full, directory)
            if not full['passed']:
                # A cell is the acceptance unit: never publish selected samples
                # from a batch that failed output equivalence or cleanup.
                checklist.append(entry)
                continue
            completed.append((experiment, cell, full, full_path))
            for row in full['runs']:
                raw = full_path.parent / Path(row['raw_directory']).name
                base = flatten(experiment, cell, full, row, raw)
                flat.append(base)
                run_checks.append(dict(experiment=experiment, cell=cell, task=full['task'], round=row['round'],
                    mode=row['mode'], variant=row.get('variant', row['mode']), passed=row['passed'],
                    body_direct_io=all(o['body_io_fds'] and all(fd['direct'] for fd in o['body_io_fds']) for o in row['observations']),
                    cleanup_zero=not any(row['cleanup'].values()) and not row.get('cleanup_errors'),
                    cgroup_removed=row['cgroup_removed'],
                    patch_bytes_equal=(full.get('equivalence') or full).get('all_branch_patches_byte_equal', 'N/A'),
                    exit_codes_equal=(full.get('equivalence') or full).get('tool_exit_codes_equal', 'N/A'),
                    test_counts_equal=(full.get('equivalence') or full).get('test_counts_equal', 'N/A'),
                    raw=str(raw.relative_to(ROOT))))
                for observation in row['observations']:
                    stages.append(dict(experiment=experiment, cell=cell, task=full['task'], round=row['round'],
                        variant=row.get('variant', row['mode']), stage=observation['stage'],
                        sandbox_count=observation['sandbox_count'], physical_mib=observation['physical_union_bytes'] / MIB,
                        file_cache_mib=observation['file_cache_union_bytes'] / MIB,
                        cgroup_current_mib=observation['cgroup_memory_current_bytes'] / MIB,
                        cgroup_peak_mib=observation['cgroup_memory_peak_bytes'] / MIB,
                        monotonic_ns=observation['monotonic_ns'], raw=str(raw.relative_to(ROOT))))
                if experiment == 'E3':
                    for generation in row['generations']:
                        g = generation
                        capture = next(c for c in row['capture_timings']
                                       if c['operation'] == f'g{g["generation"]}-snapshot-fork')
                        flat.append(dict(experiment=experiment, cell=cell, task=full['task'], round=row['round'],
                            mode='idax', variant=row['variant'], concurrency=3, row_type='generation',
                            generation=g['generation'], passed=row['passed'], raw=str(raw.relative_to(ROOT)),
                            snapshot_capture_ms=g['snapshot_capture_ns'] / 1e6,
                            snapshot_prepare_ms=g['snapshot_prepare_ns'] / 1e6,
                            snapshot_handoff_ms=capture['idax']['handoff_ns'] / 1e6,
                            snapshot_save_ms=g['snapshot_save_ns'] / 1e6, fork_ms=g['fork_ns'] / 1e6,
                            disk_mib=g['disk']['total_allocated_bytes'] / MIB,
                            disk_delta_mib=(g['disk']['total_allocated_bytes'] - row['disk_before_start']['total_allocated_bytes']) / MIB,
                            retired_pfn_mib=g['resident_pfn_bytes'] / MIB,
                            ready_pfn_mib=g['ready_pfn_bytes'] / MIB,
                            retirement_settle_seconds=g['retirement_settle_seconds'],
                            gc_pass_count=g['gc_pass_count'],
                            shared_pages=g['sharing']['fully_shared_pages'], pages_per_child=g['sharing']['pages_per_child'],
                            incremental_file_union_mib=g['sharing']['file_pfn_union_bytes'] / MIB))
                if experiment == 'E1' and row['round'] == 1 and row['mode'] == 'overlaybd':
                    out = RESULTS / 'task-output' / cell; out.mkdir(parents=True, exist_ok=True)
                    for patch in raw.glob('*/patch.diff'):
                        shutil.copyfile(patch, out / (patch.parent.name + '.diff'))
                if experiment in ('E3', 'E4'):
                    out = RESULTS / 'evidence' / experiment.lower() / f"r{row['round']}-{row['variant']}"
                    out.mkdir(parents=True, exist_ok=True)
                    patterns = ['g1-child-*.csv', 'g6-child-*.csv'] if experiment == 'E3' else ['incremental-child-*.csv']
                    for pattern in patterns:
                        for source in raw.glob(pattern):
                            shutil.copyfile(source, out / source.name)
        checklist.append(entry)
    csv_write(RESULTS / 'experiment_checklist.csv', checklist)
    if not flat:
        print('No completed data yet; checklist written.')
        return
    csv_write(RESULTS / 'paper_eval_summary.csv', flat)
    csv_write(RESULTS / 'memory_stages.csv', stages)
    csv_write(RESULTS / 'run_checklist.csv', run_checks)
    save(RESULTS / 'experiment_checklist.json', checklist)
    summaries = []
    for experiment, cell, full, _ in completed:
        rows = [r for r in flat if r['experiment'] == experiment and r['cell'] == cell and r['row_type'] == 'run']
        for variant in sorted({r['variant'] for r in rows}):
            selected = sorted((r for r in rows if r['variant'] == variant), key=lambda r: r['round'])
            metrics = {}
            for key in selected[0]:
                if key in ('round', 'concurrency', 'passed', 'generation', 'gc_enabled'):
                    continue
                values = [r[key] for r in selected if isinstance(r.get(key), (int, float))]
                if values:
                    metrics[key] = dict(raw=values, median=stats.median(values), min=min(values), max=max(values))
            summaries.append(dict(experiment=experiment, cell=cell, variant=variant, metrics=metrics))
    save(RESULTS / 'statistics.json', summaries)
    coverage_checklist(checklist)
    write_report(flat, checklist, completed)
    plots(flat)
    print(f'Published {len(flat)} raw rows, {len(completed)} experiment cells')


def write_report(flat, checklist, completed):
    lines = ['# IDAX / Firecracker 论文评估完整报告', '',
        '生成时间：' + datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds') + '。', '',
        '## 1. 实验环境与公平对照', '',
        '物理宿主为双路 Xeon Platinum 8562Y+、503 GiB 内存。专用 L1 为 24 GiB / 16 vCPU；'
        '选择 socket 0 的 16 个物理核并固定 2 GHz，KSM 关闭。每个 Firecracker 沙箱为 2 vCPU / 2 GiB，'
        'host/guest 均为已移植的 Linux 6.19.9，Firecracker 1.15.1-patch-v1，tools 0.1.0-idax.5。', '',
        'pool、DAMON、压缩均关闭；正文 FD 逐次核验 O_DIRECT，durable FLUSH 沿用未修改的 M1 证据。'
        'IDAX 采用 M1.5 fast VSOCK 和 128 KiB 恢复预填；broker 保留 source-only 准备及仅交接阶段关闭窗口预填的行为。'
        '两种镜像先完成转换，每组开始前清空专用 L1 页缓存。每个配置内串行交替顺序，E1 三轮，其余两轮。', '',
        '[完整清单](experiment_checklist.csv) · [全部原始数值 CSV](paper_eval_summary.csv) · '
        '[中位数与 min/max](statistics.json) · [逐阶段内存](memory_stages.csv) · [逐组验收清单](run_checklist.csv) · '
        '[计划逐项覆盖与缺口](coverage_checklist.csv) · [复现与口径](README.md)', '',
        '首次 Xarray 六组因只读 `cat | head` 的 SIGPIPE 竞态未通过严格退出码检查，整批排除并保留'
        '[原始结果与诊断](excluded_preflight.json)。后续所有论文回放统一让管道 head 消费剩余输入，'
        '保留命令文本、pipefail 和真实失败；最终统计全部来自适配后的完整重跑，不选择性保留旧批样本。', '',
        '| 实验 | 配置 | 状态 | 完成组数 |', '| --- | --- | --- | ---: |']
    for c in checklist:
        lines.append(f"| {c['experiment']} | {c['cell']} | [{c['status']}]({c['evidence']}) | {c['runs']} |")
    lines += ['', 'PASS 表示该配置的执行、一致性和清理验收通过，不代表计划中的每项性能预期都成立。'
              'EQ3 的 native 回收与 Round 4 历史消融缺口在逐项覆盖清单中单列。', '',
              '内存 PFN 是 L1 服务进程与相关驻留 backing 的去重并集，取若干阶段的采样最大值；'
              '不包括全部内核 slab/EPT，不能称为连续物理峰值。memory.peak 独立记录。'
              '内存积分是 50 ms memory.current 梯形积分，覆盖 start 至最终任务观测，包含采样、early 分支结果收集和退役开销。', '',
              '## 2. E1：三仓库端到端结果', '',
              '表内为 R1 / R2 / R3 → **中位数** [min, max]；变化为 IDAX 相对 OverlayBD 的中位数变化。', '',
              '| 仓库 | 指标 | OverlayBD 原始值 → 中位数 [范围] | IDAX 原始值 → 中位数 [范围] | 变化 |',
              '| --- | --- | --- | --- | ---: |']
    for cell in ('xarray', 'sphinx', 'prettier'):
        rows = [r for r in flat if r['experiment'] == 'E1' and r['cell'] == cell]
        if not rows:
            continue
        for metric, label in LABELS.items():
            groups = {mode: [r[metric] for r in sorted(rows, key=lambda r: r['round']) if r['mode'] == mode and metric in r]
                      for mode in ('overlaybd', 'idax')}
            if not all(groups.values()):
                continue
            a, b = groups['overlaybd'], groups['idax']; baseline = stats.median(a)
            delta = (f'{stats.median(b) - baseline:+.2f} ms' if metric in ('snapshot_prepare_ms', 'snapshot_handoff_ms')
                     else f'{(stats.median(b) / baseline - 1) * 100:+.1f}%' if baseline else '—')
            lines.append(f'| {rows[0]["task"]} | {label} | {sample_display(a)} | {sample_display(b)} | {delta} |')
    lines += ['']
    for cell in ('xarray', 'sphinx', 'prettier'):
        rows = [r for r in flat if r['experiment'] == 'E1' and r['cell'] == cell]
        if not rows:
            continue
        def delta(key):
            med = {m: stats.median(r[key] for r in rows if r['mode'] == m) for m in ('overlaybd','idax')}
            return (med['idax'] / med['overlaybd'] - 1) * 100
        lines += [f'{rows[0]["task"]}：IDAX 相对 OverlayBD 的 PFN 中位数 {delta("physical_mib"):+.1f}%，'
                  f'snapshot {delta("snapshot_ms"):+.1f}%，工具 CPU {delta("tool_cpu_s"):+.1f}%；'
                  f'early / late fork 为 {delta("early_fork_ms"):+.1f}% / {delta("late_fork_ms"):+.1f}%。', '']
    lines += ['', '准备列包含交接，不能与交接列重复相加；OverlayBD 的准备接近空操作，准备/交接的变化用绝对毫秒表示。'
              '图中柱高为中位数，黑点为原始轮次，误差线为 min/max，不是置信区间。', '',
        '![E1](e1.svg)', '', '![E1 lifecycle and CPU](e1-costs.svg)', '', '## 3. E2：并发扩展性', '',
        '每个 VM 从相同调查前缀继续执行完整主干余下命令。N=1 不执行 fork，N=4/7 一次创建 3/6 子；'
        '因此这里的 N=4 不能直接替代 E1 的七条异构分支。未测饱和点，PFN 比值只是相同并发数下的内存比值，不是实测最大沙箱密度。', '',
        '| 并发 | 模式 | 轮次 | PFN MiB | 文件缓存 MiB | cgroup peak MiB | fork ms | 工具墙钟 / CPU s |',
        '| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |']
    scale = [r for r in flat if r['experiment'] == 'E2']
    for r in scale:
        fork = f'{r["fork_ms"]:.2f}' if 'fork_ms' in r else 'N/A'
        lines.append(f'| {r["concurrency"]} | {r["mode"]} | {r["round"]} | {r["physical_mib"]:.2f} | '
                     f'{r["file_cache_mib"]:.2f} | {r["cgroup_peak_mib"]:.2f} | {fork} | {r["tool_wall_s"]:.2f} / {r["tool_cpu_s"]:.2f} |')
    curves = []
    for mode in ('overlaybd', 'idax'):
        previous = None
        for n in (1, 4, 7):
            rows = [r for r in scale if r['mode'] == mode and r['concurrency'] == n]
            if not rows:
                continue
            item = dict(mode=mode, concurrency=n, **{k: stats.median(r[k] for r in rows) for k in
                        ('physical_mib', 'file_cache_mib', 'cgroup_peak_mib', 'tool_wall_s', 'tool_cpu_s')})
            item['marginal_mib_per_sandbox'] = (item['physical_mib'] - previous['physical_mib']) / (n - previous['concurrency']) if previous else ''
            previous = item; curves.append(item)
    if curves:
        csv_write(RESULTS / 'scaling.csv', curves)
    lines += ['', '| 并发 | OBD / IDAX PFN 中位数 MiB | PFN 节省 | 内存比 OBD÷IDAX | OBD / IDAX cgroup peak 中位数 MiB | OBD / IDAX 边际 MiB/VM |',
              '| ---: | ---: | ---: | ---: | ---: | ---: |']
    for n in (1, 4, 7):
        group = {r['mode']: r for r in curves if r['concurrency'] == n}
        if len(group) != 2:
            continue
        a, b = group['overlaybd'], group['idax']
        marginal = 'N/A' if n == 1 else f'{a["marginal_mib_per_sandbox"]:.2f} / {b["marginal_mib_per_sandbox"]:.2f}'
        lines.append(f'| {n} | {a["physical_mib"]:.2f} / {b["physical_mib"]:.2f} | '
                     f'{(1-b["physical_mib"]/a["physical_mib"])*100:.1f}% | '
                     f'{a["physical_mib"]/b["physical_mib"]:.3f} | '
                     f'{a["cgroup_peak_mib"]:.2f} / {b["cgroup_peak_mib"]:.2f} | {marginal} |')
    if scale:
        lines += ['', '| 并发 | 模式 | 文件缓存中位数 MiB | fork 中位数 ms | 工具墙钟 / CPU 中位数 s |',
                  '| ---: | --- | ---: | ---: | ---: |']
        for n in (1, 4, 7):
            for mode in ('overlaybd', 'idax'):
                rows = [r for r in scale if r['concurrency'] == n and r['mode'] == mode]
                if not rows:
                    continue
                median = lambda key: stats.median(r[key] for r in rows)
                fork = f'{median("fork_ms"):.2f}' if n > 1 else 'N/A'
                lines.append(f'| {n} | {mode} | {median("file_cache_mib"):.2f} | {fork} | '
                             f'{median("tool_wall_s"):.2f} / {median("tool_cpu_s"):.2f} |')
    lines += ['', '边际内存为相邻并发点的 ΔPFN/ΔVM，绘图数据见 [scaling.csv](scaling.csv)。'
              '两个区间的斜率不同，不进行线性容量外推；表中内存比不是实测最大密度倍数。', '',
              '![E2](e2.svg)', '', '## 4. E3：多代演化与 GC', '',
              '每组连续 6 代，每代覆盖 16 MiB 热点文件并写入 16 MiB 的交替槽文件，最终活文件总量 48 MiB。'
              '一次 fork 内部完成 snapshot 捕获，再恢复两个子，删除父和一个子，仅保留一个子进入下一代。'
              'snapshot 列为内部 capture，不是 repository CLI；整个 fork 另列。', '',
              '| GC | 轮次 | 代 | capture ms | save ms | fork ms | 磁盘增量 MiB | 退役后 PFN MiB | 共享页 / 每子页数 |',
              '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    generations = [r for r in flat if r['experiment'] == 'E3' and r['row_type'] == 'generation']
    for r in generations:
        lines.append(f'| {r["variant"]} | {r["round"]} | {r["generation"]} | {r["snapshot_capture_ms"]:.2f} | '
                     f'{r["snapshot_save_ms"]:.2f} | {r["fork_ms"]:.2f} | {r["disk_delta_mib"]:.2f} | '
                     f'{r["retired_pfn_mib"]:.2f} | {r["shared_pages"]} / {r["pages_per_child"]} |')
    if generations:
        lines += ['', '| 代 | off / on capture 中位数 ms | on − off ms | off / on 磁盘增量中位数 MiB | off / on 退役后 PFN 中位数 MiB |',
                  '| ---: | ---: | ---: | ---: | ---: |']
        for generation in range(1, 7):
            rows = [r for r in generations if r['generation'] == generation]
            def medians(key):
                return [stats.median(r[key] for r in rows if r['variant'] == v) for v in ('gc-off', 'gc-on')]
            capture, disk, pfn = (medians(key) for key in ('snapshot_capture_ms', 'disk_delta_mib', 'retired_pfn_mib'))
            lines.append(f'| {generation} | {capture[0]:.2f} / {capture[1]:.2f} | {capture[1]-capture[0]:+.2f} | '
                         f'{disk[0]:.2f} / {disk[1]:.2f} | {pfn[0]:.2f} / {pfn[1]:.2f} |')
        for variant in ('gc-off', 'gc-on'):
            values = {generation: {key: stats.median(r[key] for r in generations
                      if r['variant'] == variant and r['generation'] == generation)
                      for key in ('disk_delta_mib', 'retired_pfn_mib')} for generation in (1, 6)}
            first, last = values[1], values[6]
            lines += ['', f'{variant} 第 1→6 代：磁盘增量中位数 '
                      f'{first["disk_delta_mib"]:.2f}→{last["disk_delta_mib"]:.2f} MiB，'
                      f'退役后 PFN 中位数 {first["retired_pfn_mib"]:.2f}→{last["retired_pfn_mib"]:.2f} MiB。']
        on = [r for r in generations if r['variant'] == 'gc-on']
        if all(next(r for r in on if r['round'] == n and r['generation'] == 6)['disk_delta_mib'] >
               next(r for r in on if r['round'] == n and r['generation'] == 5)['disk_delta_mib'] for n in (1, 2)):
            lines += ['', 'GC-on 两轮的最后一代磁盘占用仍增加，本次六代观测未显示活链空间收敛。']
        med = {v: stats.median(r['snapshot_capture_ms'] for r in generations if r['variant'] == v) for v in ('gc-off', 'gc-on')}
        lines += ['', f'全部代次 capture 中位数：GC off {med["gc-off"]:.2f} ms → on {med["gc-on"]:.2f} ms，'
                  f'差值 {med["gc-on"] - med["gc-off"]:+.2f} ms。同一链的代次并非独立样本；'
                  '这是后台 GC 开关下的观测差值，包含运行波动，不是同步 collector 执行时间。']
        for variant in ('gc-off', 'gc-on'):
            peak = max((r for r in generations if r['variant'] == variant), key=lambda r:r['snapshot_capture_ms'])
            lines += ['', f'{variant} 最大 capture 出现在 R{peak["round"]}/第 {peak["generation"]} 代：'
                      f'{peak["snapshot_capture_ms"]:.2f} ms，其中 handoff {peak["snapshot_handoff_ms"]:.2f} ms，'
                      f'save {peak["snapshot_save_ms"]:.2f} ms。']
        lines += ['', '两侧都有交接尾延迟，不能仅凭开关把它归因于 GC。']
        lines += ['', '| GC | 轮次 | run_gc 中位数 ms | 回收 MiB | 基线 / 销毁后 / 最终 drain 后磁盘 MiB | 最终未回收候选 | 最终保留原因 |',
                  '| --- | ---: | ---: | ---: | ---: | ---: | --- |']
        for experiment, _, full, _ in completed:
            if experiment != 'E3':
                continue
            measured_collection = sum(p['collected'] for row in full['runs'] if row['gc_enabled'] for p in row['gc_passes'])
            for row in full['runs']:
                passes = row['gc_passes'] if row['gc_enabled'] else row['final_drain_outside_measurement']['passes']
                med_gc = stats.median(p['gc_ns'] / 1e6 for p in passes)
                freed = sum(p['freed_bytes'] for p in passes) / MIB
                scope = row['variant'] + ('' if row['gc_enabled'] else '（仅最终 drain）')
                lines.append(f'| {scope} | {row["round"]} | {med_gc:.3f} | {freed:.2f} | '
                             f'{row["disk_before_start"]["total_allocated_bytes"]/MIB:.2f} / '
                             f'{row["disk_after_destroy"]["total_allocated_bytes"]/MIB:.2f} / '
                             f'{row["disk_after_gc"]["total_allocated_bytes"]/MIB:.2f} | '
                             f'{row["final_gc_unreclaimed_candidates"]} | `{passes[-1]["retained_reasons"]}` |')
            deltas = [(row['disk_after_destroy']['total_allocated_bytes'] - row['disk_before_start']['total_allocated_bytes']) / MIB
                      for row in full['runs']]
            lines += ['', f'最后一个沙箱销毁后，四组磁盘占用均回到接近各自基线，差值 '
                      f'{min(deltas):.2f}–{max(deltas):.2f} MiB；本次观测的增长发生在活链保留期间。']
            if measured_collection == 0:
                lines += ['', 'GC-on 测量期间实际回收对象数为 0；这里测到的是维护扫描开销，'
                          '没有测到回收 native 历史来源时的延迟。零可回收候选不能用作 native 无积压的证据。']
    lines += ['', 'GC on 启用已有 AgentENV image-cache 维护器，周期 1 秒。每组开始前先在计时外清空无引用缓存，'
              '两侧基线一致；on 组退役后等待两次成功的空闲回收 pass。off 组只在全部测量、销毁和服务停止后单独运行最终回收，'
              '记录计时外 drain，不将其成本算入 off 的 snapshot。原生来源的 live binding 仍可保留历史数据，'
              '这里不把 cache GC 的零可回收积压解释为生产级 native GC 完成，也不预设空间会收敛。', '',
              '独立 idaxfs 的 [BlockGC](../../../idaxfs/linux/qemu/native_block_gc.py) 属于 QEMU 控制器路径；'
              '当前 Firecracker 适配没有接入它的 active/retained/guest-root 生命周期。'
              '因此本次 E3 对原计划 EQ3 仅部分覆盖，不能据此宣称 native 历史来源已回收或长期空间有界。', '',
              '两侧每代退役后均留出至少 3 秒静置期，GC 如需更长会单独记录实际等待时间。'
              '追踪的 gc_ns 覆盖 run_gc 扫描主体与保留原因计数，不含前置 live-ref 构建和追踪文件写出。', '',
              '![E3](e3.svg)', '', '## 5. E4：机制消融', '',
              'Xarray 主干前四段执行后，新增并访问 32 MiB 文件，先 repository snapshot，再 fork 三子。'
              '`full` 同时作为两个 A/B 的参考；R1 full→zeroed-off→handoff-off，R2 反向。'
              '首访时间是 helper mmap/逐页读取与 PFN 探测 RPC 的完整墙钟，包含传输，不是纯缺页处理时间。'
              '测试计数来自 fork 前主干回放；fork 后验证每个子的新文件全量字节、补丁和逐页坐标，没有在子内额外复跑测试套件。', '',
              '| 配置 | 轮次 | snapshot ms | save ms | RAM 增量逻辑 / 已分配 MiB | fork ms | 文件 PFN 并集 MiB | 全共享页数 | 普通 RAM 页（3 子合计） |',
              '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for r in (r for r in flat if r['experiment'] == 'E4'):
        lines.append(f'| {r["variant"]} | {r["round"]} | {r["snapshot_ms"]:.2f} | {r["snapshot_save_ms"]:.2f} | '
                     f'{r["ram_delta_mib"]:.2f} / {r["ram_delta_allocated_mib"]:.2f} | {r["fork_ms"]:.2f} | '
                     f'{r["incremental_file_union_mib"]:.2f} | {r["shared_pages"]} | {r["ordinary_ram_pages_total"]} |')
    e4 = [r for r in flat if r['experiment'] == 'E4']
    if e4:
        lines += ['', '| 指标 | full：原始值 → 中位数 [范围] | zeroed-off | handoff-off |',
                  '| --- | --- | --- | --- |']
        for metric in ('snapshot_ms', 'snapshot_save_ms', 'ram_delta_mib', 'fork_ms', 'incremental_file_union_mib',
                       'fork_ready_physical_mib', 'fork_ready_file_cache_mib', 'child_first_touch_median_ms'):
            displays = [sample_display([r[metric] for r in sorted(e4, key=lambda r:r['round']) if r['variant'] == variant])
                        for variant in ('full', 'zeroed-off', 'handoff-off')]
            lines.append(f'| {metric} | ' + ' | '.join(displays) + ' |')
        median = lambda variant, key: stats.median(r[key] for r in e4 if r['variant'] == variant)
        change = lambda reference, key: (median('full', key) / median(reference, key) - 1) * 100
        lines += ['', f'zeroed 开启相对关闭：RAM 增量文件中位数变化 {change("zeroed-off", "ram_delta_mib"):+.1f}%，'
                  f'save {change("zeroed-off", "snapshot_save_ms"):+.1f}%，fork 就绪 '
                  f'{change("zeroed-off", "fork_ms"):+.1f}%，fork-ready PFN '
                  f'{change("zeroed-off", "fork_ready_physical_mib"):+.1f}%。新增文件仍是 8192 页完整 DAX 共享。', '',
                  f'完整交接相对跳过交接：新增文件 PFN 并集中位数 '
                  f'{median("handoff-off", "incremental_file_union_mib"):.2f}→{median("full", "incremental_file_union_mib"):.2f} MiB，'
                  f'变化 {change("handoff-off", "incremental_file_union_mib"):+.1f}%；整个 fork-ready 文件缓存 '
                  f'{change("handoff-off", "fork_ready_file_cache_mib"):+.1f}%，总 PFN '
                  f'{change("handoff-off", "fork_ready_physical_mib"):+.1f}%。代价是 repository snapshot '
                  f'{change("handoff-off", "snapshot_ms"):+.1f}%，fork {change("handoff-off", "fork_ms"):+.1f}%。', '',
                  'handoff-off 的三个子均有 8192 个热点文件页位于普通 RAM，但逐页坐标显示这些普通 RAM 页仍有大量宿主 PFN 共享。'
                  '因此“跳过交接”只表示没有将新增文件转成 DAX 页，不能等同于每子拥有一份独占物理副本。'
                  '本次新增文件并集节省较小，总 fork-ready PFN 未改善；该结果不支持把增量交接描述为普遍降低全部恢复内存。'
                  '首访 RPC 时间波动大，不据此推导纯缺页时延收益。']
    lines += ['', '![E4](e4.svg)', '', '既有机制结果单独引用，不与本批次样本合并：', '',
              '- [M1.5 两轮正式对照](../../improvements/M1.5_fork/experiment/report.md)：相对 M1 的 early/late fork 中位数降低 50.2% / 76.6%；包含重连和预填预算的独立 A/B。',
              '- [Round 2](../../../idaxfs/improvement/IDAX-next/idax_round2_optimization_report.md)：source-only 交接 101.794→91.184 ms。',
              '- [Round 3](../../../idaxfs/improvement/round3/idax_round3_optimization_report.md)：交接 98.083→26.394 ms，降低 73.09%；保留了被否决的全局按需方案数据。',
              '- [Round 1 归因背景](../../../idaxfs/improvement/IDAX-next/idax_root_cause_and_optimization_plan.md)：旁路削减 80–95% 查询未降低端到端 CPU。它是历史结论的出处，不是本批次新增样本。',
              '- 原计划的 Round 4 / Single-Flight “锁争用 −99%”在本工作树未找到对应实测报告或原始结果；'
              '[M1 移植计划](../../../docs/sandbox/idax_firecracker_agentenv_m1_plan.md)还明确将 singleflight 列为不移植项。'
              '该数字不计入当前 Firecracker 机制收益。', '',
              '## 6. 一致性、清理与局限', '',
              '每个实验配置的结果 JSON 保存通过状态、退出向量、O_DIRECT FD 核验、进程/ublk/来源 FD 残留、cgroup 删除和宿主频率/KSM 恢复。'
              'E1 另保存所有分支补丁与 pytest/Jest 计数；预期失败沿用冻结 Agent 轨迹，一致回放不表示所有候选修复成功。'
              'E3/E4 逐页 PFN 坐标见 [evidence](evidence/)，完整字节验证与原始结果同存。', '',
              '最终检查见 [validation.json](validation.json)、[cleanup.json](cleanup.json)。未增加 SHA256 或产物哈希门禁。', '',
              '边界：单一物理机上的受控嵌套 KVM 环境；不启用 pool/DAMON；仅三个任务；E1 每侧三轮，其余两轮；'
              '没有统计显著性、最大密度、无限代空间有界或跨节点可用性的结论。E4 人工热点文件只证明机制作用，不能混同真实应用收益。']
    (RESULTS / 'paper_eval_report.md').write_text('\n'.join(lines) + '\n')


def plots(flat):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams.update({'font.size': 9, 'svg.fonttype': 'none'})
    colors = ['#2077b4', '#dc7d28', '#648d42']
    def export(fig, name):
        preview = ROOT / 'build/paper-eval'; preview.mkdir(exist_ok=True)
        fig.savefig(RESULTS / (name + '.svg'))
        fig.savefig(preview / (name + '.png'), dpi=150)
        plt.close(fig)
    for plot_name, experiment, keys, titles, groups, variant_key in [
        ('e1', 'E1', ['physical_mib', 'file_cache_mib', 'early_fork_ms', 'late_fork_ms'],
         ['PFN union (MiB)', 'File cache (MiB)', 'Early fork (ms)', 'Late fork (ms)'], ['xarray', 'sphinx', 'prettier'], 'mode'),
        ('e1-costs', 'E1', ['start_ms', 'snapshot_ms', 'snapshot_save_ms', 'tool_cpu_s'],
         ['Cold start (ms)', 'Repository snapshot (ms)', 'Snapshot save (ms)', 'Tool CPU (s)'], ['xarray', 'sphinx', 'prettier'], 'mode'),
        ('e4', 'E4', ['snapshot_save_ms', 'ram_delta_mib', 'incremental_file_union_mib', 'fork_ms'],
         ['Snapshot save (ms)', 'RAM delta (MiB)', 'New-file PFN union (MiB)', 'Fork (ms)'], ['ablations'], 'variant')]:
        rows = [r for r in flat if r['experiment'] == experiment]
        if not rows:
            continue
        variants = ['overlaybd', 'idax'] if experiment == 'E1' else ['full', 'zeroed-off', 'handoff-off']
        fig, axes = plt.subplots(1, 4, figsize=(13, 3.5), layout='constrained')
        for ax, key, title in zip(axes, keys, titles):
            width = .8 / len(variants)
            for i, variant in enumerate(variants):
                for j, group in enumerate(groups):
                    values = [r[key] for r in rows if r['cell'] == group and r[variant_key] == variant and key in r]
                    if not values:
                        continue
                    center = j - .4 + width * (i + .5); med = stats.median(values)
                    ax.bar(center, med, width, color=colors[i], label=variant if j == 0 else None, alpha=.85)
                    ax.errorbar(center, med, yerr=[[med-min(values)], [max(values)-med]], color='black', capsize=3, fmt='none')
                    ax.scatter([center] * len(values), values, color='black', s=10, zorder=3)
            ax.set_title(title); ax.set_xticks(range(len(groups)), groups); ax.set_ylim(bottom=0); ax.grid(axis='y', alpha=.2)
        axes[0].legend(fontsize=7); export(fig, plot_name)
    scale = [r for r in flat if r['experiment'] == 'E2']
    if scale:
        fig, axes = plt.subplots(1, 3, figsize=(11, 3.5), layout='constrained')
        for ax, key, title in zip(axes, ['physical_mib', 'file_cache_mib', 'cgroup_peak_mib'],
                                  ['PFN union (MiB)', 'File cache (MiB)', 'Cgroup peak (MiB)']):
            for color, mode in zip(colors, ('overlaybd', 'idax')):
                ns = sorted({r['concurrency'] for r in scale if r['mode'] == mode})
                values = [[r[key] for r in scale if r['mode'] == mode and r['concurrency'] == n] for n in ns]
                med = [stats.median(v) for v in values]
                ax.errorbar(ns, med, yerr=[[m-min(v) for m,v in zip(med,values)], [max(v)-m for m,v in zip(med,values)]],
                            marker='o', color=color, label=mode, capsize=3)
            ax.set_title(title); ax.set_xlabel('Concurrent sandboxes'); ax.set_xticks([1,4,7]); ax.set_ylim(bottom=0); ax.grid(alpha=.2)
        axes[0].legend(); export(fig, 'e2')
    gens = [r for r in flat if r['experiment'] == 'E3' and r['row_type'] == 'generation']
    if gens:
        fig, axes = plt.subplots(1, 3, figsize=(11, 3.5), layout='constrained')
        for ax, key, label in zip(axes, ['disk_delta_mib', 'retired_pfn_mib', 'snapshot_capture_ms'],
                                 ['Allocated disk delta (MiB)', 'Retired-group PFN (MiB)', 'Capture (ms)']):
            for i, variant in enumerate(('gc-off', 'gc-on')):
                for n in (1,2):
                    rows = sorted((r for r in gens if r['variant'] == variant and r['round'] == n), key=lambda r:r['generation'])
                    ax.plot([r['generation'] for r in rows], [r[key] for r in rows], marker='o', color=colors[i],
                            linestyle='-' if n==1 else '--', label=f'{variant} R{n}')
            ax.set_title(label); ax.set_xlabel('Generation'); ax.set_ylim(bottom=0); ax.grid(alpha=.2)
        axes[0].legend(fontsize=7); export(fig, 'e3')


if __name__ == '__main__':
    main()
