#!/usr/bin/env python3
"""Render the IDAX / OverlayBD result document from the exported CSV tables."""
import csv
import json
from pathlib import Path
import statistics

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT/'performance/data'
TASKS = ['prettier-6604','sphinx-7590','xarray-6992']
STRATEGIES = ['grpo','bpo','tvcache-parallel']
NAMES = {'prettier-6604':'Prettier','sphinx-7590':'Sphinx','xarray-6992':'Xarray',
         'grpo':'GRPO','bpo':'BPO','tvcache-parallel':'并发 TVCache'}


def read(name):
    return list(csv.DictReader((DATA/(name+'.csv')).open()))


def median(rows, field):
    values = [float(row[field]) for row in rows if row.get(field) not in ('',None)]
    return statistics.median(values) if values else None


def show(value, scale=1, decimals=3):
    return '—' if value is None else f'{value/scale:.{decimals}f}'


def pair(rows, field, scale=1, decimals=3):
    return ' / '.join(show(median([r for r in rows if r['system']==s],field),scale,decimals) for s in ['IDAX','OverlayBD'])


def table(header, rows):
    return '\n'.join(['| '+' | '.join(header)+' |','| '+' | '.join(['---']*len(header))+' |',
                      *['| '+' | '.join(map(str,row))+' |' for row in rows]])+'\n'


def current_sections():
    from core_agent_current import CURRENT, PREVIOUS, CASES
    summary = read('summary')
    def value(series, task, strategy, system, metric):
        rows = [r for r in summary if (r['series'], r['task'], r['strategy'], r['system'], r['metric']) ==
                (series, task, strategy, system, metric)]
        assert len(rows) == 1 and int(rows[0]['n']) == 2
        return float(rows[0]['median'])
    lines = ['## 当前实现与最新结果（Round 3）', '',
        '当前实现启用 `handoff_source_only=true` 和 `handoff_lazy_windows=true`：交接期间并行准备来源，'
        '父 VM 的来源和紧凑窗口 EPT 在后续访问时建立；运行时保持 `window_eager_prefault=true`，'
        '子分支 restore 完成热范围 EPT 准备。实现快照为 `build/idax-round3/scoped`。', '',
        '最新配对测量覆盖 **7 条 rollout 的 Sphinx/GRPO、Xarray/GRPO、Xarray/BPO**，共 **12 个正常样本**；'
        'Round 2 行为另有相同场景的 **12 个正常样本**。每侧两轮，固定 2.8 GHz，按相反顺序运行。'
        '以下取两轮中位数，数值按 **IDAX / OverlayBD** 排列，时间不含模型推理。', '']
    rows = []
    for task, strategy in CASES:
        row = [NAMES[task]+' / '+NAMES[strategy]]
        for metric, scale, digits in [('tools_sum_ms', 1000, 3), ('tools_cpu_sum_ms', 1000, 3),
                                      ('pfn_union_mib', 1, 1), ('file_data_cache_union_mib', 1, 1)]:
            row.append(' / '.join(show(value(CURRENT, task, strategy, system, metric), scale, digits)
                                  for system in ['IDAX', 'OverlayBD']))
        rows.append(row)
    lines += [table(['场景（7 条轨迹）', '工具累计 s', '工具 CPU s', '总内存 MiB', '文件缓存并集 MiB'], rows), '',
        '### Xarray/BPO：交接、保存与恢复', '',
        'checkpoint、handover、save 为两个切点之和；restore 为六个子沙箱 ready 时间的均值。'
        '变化列比较 Round 3 与 Round 2，OverlayBD 列取 Round 3 同期配对值。', '']
    rows = []
    for metric, label in [('checkpoint_handoff_sum_ms', '驻留页交接 ms'),
                          ('checkpoint_sum_ms', '完整 checkpoint ms'),
                          ('save_total_sum_ms', '完整快照保存 ms'),
                          ('restore_mean_ms', '平均 restore ms')]:
        a = value(PREVIOUS, 'xarray-6992', 'bpo', 'IDAX', metric)
        b = value(CURRENT, 'xarray-6992', 'bpo', 'IDAX', metric)
        c = value(CURRENT, 'xarray-6992', 'bpo', 'OverlayBD', metric)
        rows.append([label, show(a), show(b), f'{(b/a-1)*100:+.2f}%',
                     '—' if metric == 'checkpoint_handoff_sum_ms' else show(c)])
    lines += [table(['指标', 'Round 2', '当前实现', '变化', '同期 OverlayBD'], rows), '',
        '交接两轮为 **25.419 / 27.370 ms**，完整 checkpoint 为 **103.487 / 102.219 ms**。'
        '内部暂停阶段中位数为 **67.975 ms**，后续 BlockGC 为 **33.762 ms**；'
        '控制器的完整 checkpoint 包含这两个阶段。独立剖面中，交接窗口的同步 EPT 预填由 **49.393 ms** 降至 **0 ms**，'
        '来源预读提交为 **0.131 ms**。', '',
        '### 验证与当前成本', '',
        'Round 2 与当前实现的 24 个样本通过冷缓存、资源配额、O_DIRECT、来源 PFN、恢复范围和清理检查；'
        '**168 组终态文件逐字节一致**。性能脚本单测 141 项、普通单测 68 项、Rust 后端 29 项通过；'
        'KASAN 完成 smoke、startup-lifecycle、branch、checkpoint-faults 四阶段。', '',
        'K2 两轮中位数：冷 read **397.366 ms**、冷 mmap **354.965 ms**；'
        'read 长期设备描述为 **0**，mmap 为 **0.500 MiB/VM**。'
        '小型 K1 交接因两次 QMP 策略切换增加 **0.35–0.79 ms**。', '',
        'Sphinx / Xarray 的 GRPO 工具 CPU 分别为同期 OverlayBD 的 **1.156× / 1.074×**。'
        '独立剖面将主要成本定位到首次来源映射、运行时窗口预填和 Host filemap folio 加入争用；'
        '当前完整 checkpoint 中还包含来源回收与目录同步。', '',
        '当前结果和 Round 2 对照在 [summary.csv](data/summary.csv) 中分别标为 '
        '`round3-current`、`round3-baseline`；逐次原值与来源见 [数据说明](data/README.md)。'
        '机制、K1/K2/K3 和剖面详情见 [Round 3 报告](../improvement/round3/idax_round3_optimization_report.md)，'
        '来源准备优化见 [Round 2 报告](../improvement/IDAX-next/idax_round2_optimization_report.md)。', '']
    return lines


def main():
    samples = read('samples')
    memory = {r['sample_id']:r for r in read('memory')}
    cache = {r['sample_id']:r for r in read('page-cache')}
    normal = [dict(r,**{k:v for source in [memory[r['sample_id']],cache[r['sample_id']]] for k,v in source.items()
                       if k not in r}) for r in samples if r['origin']=='normal']
    traced = [r for r in samples if r['origin']=='io_trace']
    coverage = [r for r in read('coverage') if r.get('series', 'matrix-20261202') == 'matrix-20261202']
    cases = [(count,task,strategy) for count in [4,7] for task in TASKS for strategy in STRATEGIES]
    def select(rows,count,task,strategy):
        return [r for r in rows if int(r['rollout_count'])==count and r['task']==task and r['strategy']==strategy]
    completed = sum(r['status']=='complete' for r in coverage)
    progress = '18 个场景全部完成' if completed == 18 else f'当前完成 {completed}/18 个完整场景'
    lines=['# IDAX / OverlayBD：真实 agent 性能结果','',
        *current_sections(),
        '## 完整矩阵（2026-12-02）', '',
        '本节记录来源准备与交接期窗口优化之前的完整矩阵，测量快照为 `build/agent-performance/idax`，'
        '数据标识为 `matrix-20261202`。', '',
        f'三项任务、三种策略、4 / 7 条 rollout。**{progress}**，'
        f'收录 **{len(normal)} 个正常样本、{len(traced)} 个详细 I/O 样本**，另保留 15 个历史样本。','',
        '正常测量每侧两次，顺序为 OverlayBD→IDAX、IDAX→OverlayBD。表格数值按 **IDAX / OverlayBD** 排列；'
        '正常样本取两次中位数，范围见 [summary.csv](data/summary.csv)，逐次原值见 [samples.csv](data/README.md)。'
        '时间不包含模型推理。','']
    ratios = {}
    for metric in ['tools_sum_ms','tools_cpu_sum_ms','pfn_union_mib','file_data_cache_union_mib','restore_mean_ms','checkpoint_sum_ms','save_total_sum_ms']:
        values=[]
        for count,task,strategy in cases:
            group=select(normal,count,task,strategy)
            a=median([r for r in group if r['system']=='IDAX'],metric)
            b=median([r for r in group if r['system']=='OverlayBD'],metric)
            if a is not None and b:
                values.append(a/b)
        ratios[metric]=values
    if len(ratios['pfn_union_mib'])==18:
        def reductions(metric):
            values=[(1-value)*100 for value in ratios[metric]]
            return f'{min(values):.1f}%–{max(values):.1f}%'
        tool=ratios['tools_sum_ms']; cpu=ratios['tools_cpu_sum_ms']; checkpoint=ratios['checkpoint_sum_ms']; full_save=ratios['save_total_sum_ms']
        lines += [f"IDAX 在全部 18 个场景的总内存下降 **{reductions('pfn_union_mib')}**，"
                  f"文件缓存物理并集下降 **{reductions('file_data_cache_union_mib')}**。"
                  f"12 个分支场景的 restore 平均时延下降 **{reductions('restore_mean_ms')}**。",'',
                  f"工具累计耗时变化为 **{(min(tool)-1)*100:+.1f}% 至 {(max(tool)-1)*100:+.1f}%**"
                  f"（{sum(value<1 for value in tool)}/18 个场景下降）；工具 CPU 增加 "
                  f"**{(min(cpu)-1)*100:.1f}%–{(max(cpu)-1)*100:.1f}%**。"
                  f"保存前处理（冻结、封层与共享准备）累计耗时为 OverlayBD 的 **{min(checkpoint):.2f}–{max(checkpoint):.2f} 倍**，"
                  f"完整快照保存耗时为 **{min(full_save):.2f}–{max(full_save):.2f} 倍**。",'']
    if (DATA/'comparison.png').exists():
        lines += ['![IDAX / OverlayBD 指标比值](data/comparison.png)','',
                  '图上方为 Round 3 当前实现的三组 Canary，下方为 2026-12-02 完整矩阵。'
                  '低于 1 表示 IDAX 的耗时或占用更小；FS + sharing 是保存前处理，Full save 是完整快照保存。'
                  'GRPO 的快照保存 / restore 不适用。'
                  '[SVG 原图](data/comparison.svg)。','']
    for count in [4,7]:
        lines += [f'### {count} 条 rollout：工具与内存','',
            '工具累计时间将并行命令分别累计；任务墙钟包含启动、分叉保存、恢复和工具执行。总内存按驻留 PFN 去重。','']
        rows=[]
        for task in TASKS:
            for strategy in STRATEGIES:
                group=select(normal,count,task,strategy)
                rows.append([NAMES[task],NAMES[strategy],pair(group,'tools_sum_ms',1000),
                    pair(group,'task_wall_ms',1000),pair(group,'tools_cpu_sum_ms',1000),
                    pair(group,'pfn_union_mib',1,1),pair(group,'execution_peak_mib',1,1)])
        lines += [table(['任务','策略','工具累计 s','任务墙钟 s','工具 CPU s','总内存 MiB','执行峰值 MiB'],rows),'']
    lines += ['### 沙箱快照保存与 restore','',
        '**保存前处理**包括冻结/写回、后端持久封层，以及 IDAX 的来源目录更新、驻留文件页共享交接和映射准备。'
        '**完整快照保存**还包括 host 导出卸载、RAM/device 保存、根盘与元数据同步；保存前处理已包含在其中。'
        '表中累计值按实际保存次数求和；派生多个子沙箱可复用同一份快照。','',
        '**restore ready** 从开始创建子沙箱后端计时，到 RAM/device、来源关联及 thaw 完成。'
        '“恢复区间并集”合并任务中所有恢复组的起止区间，重叠部分只计一次。'
        '四条与七条 rollout 分别恢复 3 / 6 个子沙箱。GRPO 独立启动所有沙箱，checkpoint 和 restore 均不适用。','']
    rows=[]
    for count,task,strategy in cases:
        if strategy=='grpo':continue
        group=select(normal,count,task,strategy)
        rows.append([count,NAMES[task],NAMES[strategy],show(median(group,'checkpoint_count'),1,0),pair(group,'checkpoint_sum_ms',1,1),
            pair(group,'save_total_sum_ms',1,1),pair(group,'restore_mean_ms',1,1),
            pair(group,'restore_max_ms',1,1),pair(group,'restore_groups_union_ms',1,1)])
    lines += [table(['rollout','任务','策略','保存次数','保存前处理累计 ms','完整快照保存累计 ms','restore 平均 ms','restore 最慢 ms','恢复区间并集 ms'],rows),'',
        'restore 平均和最慢值先在单次样本内统计，再取两次中位数。逐切点与暂停见 [checkpoints.csv](data/README.md)，逐子沙箱的后端创建、RAM 加载和 prefault 见 '
        '[restores.csv](data/README.md)。','']
    example=select(normal,7,'xarray-6992','bpo')
    old_example=[r for r in samples if r['origin']=='historical' and r['system']=='OverlayBD' and
                 r['rollout_count']=='7' and r['task']=='xarray-6992' and r['strategy']=='bpo']
    lines += ['以 **七条 Xarray／BPO** 为例，下面是两次保存的累计分项，两侧各取两次测量中位数：','',
        table(['分项','IDAX / OverlayBD（ms）'],[
            [label,pair(example,metric,1,1)] for label,metric in [
                ('冻结与写回','checkpoint_freeze_sum_ms'),
                ('后端封层与持久发布','checkpoint_backend_sum_ms'),
                ('驻留文件页共享交接与映射准备','checkpoint_handoff_sum_ms'),
                ('来源目录更新、回收与其它控制开销','checkpoint_other_sum_ms'),
                ('保存前处理合计','checkpoint_sum_ms'),
                ('完整快照保存（含上述处理）','save_total_sum_ms')]]),'',
        f"因此，{pair(example,'checkpoint_sum_ms',1,1)} ms 比较的是保存前处理；完整快照保存为 "
        f"{pair(example,'save_total_sum_ms',1,1)} ms。IDAX 的前处理主要耗在共享页交接和映射准备，"
        f"后端封层与持久发布为 {pair(example,'checkpoint_backend_sum_ms',1,1)} ms。",'',
        f"保留的同场景 OverlayBD 历史记录也是两次保存：保存前处理累计 {show(median(old_example,'checkpoint_sum_ms'),1,1)} ms，"
        f"完整保存累计 {show(median(old_example,'save_total_sum_ms'),1,1)} ms。该历史记录保存了独立的 L1 内核信息，原始来源见 [数据说明](data/README.md)。"
        '当前交接与保存阶段见[核心机制与原生 Checkpoint](../../docs/design/03-core-mechanisms.md)。','',
        '### Page cache 与内存积分','',
        '文件数据缓存物理并集 = guest 普通文件缓存页与 host 来源正文缓存的 PFN 并集。'
        'guest 目录页、块设备缓冲页和 RAM snapshot 单列。各缓存分项已包含在总内存中。','']
    rows=[]
    for count,task,strategy in cases:
        group=select(normal,count,task,strategy)
        rows.append([count,NAMES[task],NAMES[strategy],pair(group,'file_data_cache_union_mib',1,1),
            pair(group,'guest_file_cache_sum_mib',1,1),pair(group,'source_body_union_mib',1,1),
            pair(group,'ram_snapshot_cache_mib',1,1),pair(group,'execution_gib_seconds',1,2)])
    lines += [table(['rollout','任务','策略','文件缓存物理并集 MiB','guest Cached−Shmem MiB','来源正文 MiB','RAM snapshot MiB','执行内存 GiB·s'],rows),'',
        '终态观察在工具完成后、沙箱清理前进行。原始页范围、inode 类型分类、地址翻译和缺项计数随样本保存。'
        '详情见 [page-cache.csv](data/README.md)、[memory.csv](data/README.md)，首次工具前及真实切点的 guest 分类见 [cache-boundaries.csv](data/README.md)。','',
        '### 真实命令的文件 I/O','',
        '每侧独立回放同一轨迹一次，跟踪普通文件的 read/pread/readv、write/pwrite/writev 和同步。'
        '以下读取、写入时间是所有对应 syscall 的累计时长；并行调用分别累计。','']
    all_io=read('file-io');io_summary=[]
    for sample in traced:
        group=[r for r in all_io if r['sample_id']==sample['sample_id']]
        result=dict(sample)
        for field in ['logical_read_bytes','logical_write_bytes','read_calls','write_calls','read_syscall_sum_ms',
                      'write_syscall_sum_ms','fsync_calls','fdatasync_calls','fsync_sum_ms','fdatasync_sum_ms',
                      'backend_read_bytes','backend_write_bytes','guest_block_read_bytes','guest_block_write_bytes',
                      'unclassified_calls','unfinished_calls','trace_calls','recovered_deleted_calls']:
            result[field]=sum(float(r[field]) for r in group if r.get(field) not in ('',None))
        for name in ['fsync','fdatasync']:
            if result[name+'_calls'] == 0:
                result[name+'_sum_ms'] = ''
        base=[r for r in normal if all(r[k]==sample[k] for k in ['task','strategy','rollout_count','system'])]
        baseline=median(base,'tools_sum_ms')
        result['probe_wall_ratio']=float(sample['tools_sum_ms'])/baseline if baseline else ''
        io_summary.append(result)
    with (DATA/'io-summary.csv').open('w',newline='') as stream:
        fields=list(dict.fromkeys(k for r in io_summary for k in r))
        writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader();writer.writerows(io_summary)
    rows=[]
    for count,task,strategy in cases:
        group=select(io_summary,count,task,strategy)
        rows.append([count,NAMES[task],NAMES[strategy],pair(group,'logical_read_bytes',1<<20,2),
            pair(group,'logical_write_bytes',1<<20,2),pair(group,'read_syscall_sum_ms',1,1),
            pair(group,'write_syscall_sum_ms',1,1),pair(group,'probe_wall_ratio',1,2)])
    lines += [table(['rollout','任务','策略','逻辑读 MiB','逻辑写 MiB','read 累计 ms','write 累计 ms','跟踪/正常工具时间'],rows),'',
        '调用次数、fsync/fdatasync、缺页、guest 块设备和后端实际 I/O 保存在 '
        '[io-summary.csv](data/README.md)、[file-io.csv](data/README.md) 与 [tools.csv](data/README.md)。'
        '整场共享设备 I/O 单列在 [backend-io.csv](data/README.md)。','']
    if traced and all(row['fsync_calls'] == row['fdatasync_calls'] == 0 for row in io_summary):
        lines += [f'{len(traced)} 次详细回放中，两侧原始工具命令的普通文件 fsync 和 fdatasync 调用数均为 **0**，'
                  '对应同步耗时为“不适用”。快照的持久化同步计入前面的封层和完整保存时间。','']
    elif traced:
        sync_rows=[]
        for count,task,strategy in cases:
            group=select(io_summary,count,task,strategy)
            sync_rows.append([count,NAMES[task],NAMES[strategy],pair(group,'fsync_calls',1,0),
                pair(group,'fsync_sum_ms',1,1),pair(group,'fdatasync_calls',1,0),pair(group,'fdatasync_sum_ms',1,1)])
        lines += [table(['rollout','任务','策略','fsync 次数','fsync 累计 ms','fdatasync 次数','fdatasync 累计 ms'],sync_rows),'']
    lines += ['### 完整矩阵的环境校准与复现','',
        '完整矩阵双方使用相同 L1、CPU 绑定和固定 2.8 GHz。每个沙箱 2 vCPU / 3072 MiB，'
        'L1 为 24 vCPU / 24576 MiB，KSM 关闭。四条路径是七条真实路径中的固定子集，双方执行同一清单。','',
        '下表保留七条 rollout 的历史 OverlayBD 单次值，并列矩阵批次的两次中位数，单位为秒。','']
    rows=[]
    for task in TASKS:
        for strategy in STRATEGIES:
            old=[r for r in samples if r['origin']=='historical' and r['system']=='OverlayBD' and r['task']==task and r['strategy']==strategy]
            current=[r for r in select(normal,7,task,strategy) if r['system']=='OverlayBD']
            rows.append([NAMES[task],NAMES[strategy],show(median(old,'tools_sum_ms'),1000),show(median(current,'tools_sum_ms'),1000),
                show(median(old,'tools_cpu_sum_ms'),1000),show(median(current,'tools_cpu_sum_ms'),1000)])
    lines += [table(['任务','策略','历史工具累计','矩阵工具累计','历史工具 CPU','矩阵工具 CPU'],rows),'',
        '历史基线的 CPU 频率未记录，L1 内核也不同；矩阵比值使用同批次配对数据。'
        '15 个历史样本的绝对值和来源继续保存在 [samples.csv](data/README.md)。','',
        '原始命令与终态文件逐字节比较结果见 [audit.json](data/README.md)，'
        '18 个场景的采集状态见 [coverage.csv](data/coverage.csv)。输入、计时边界、运行与复算命令见 '
        '[TESTING.md](TESTING.md)。','']
    (ROOT/'performance/RESULTS.md').write_text('\n'.join(lines))
    print(f'rendered {len(normal)} normal, {len(traced)} traced samples; {completed}/18 complete')


if __name__=='__main__':
    main()
