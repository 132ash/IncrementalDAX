#!/usr/bin/env python3
"""Summarize the retained samples without treating harness waits as FS latency."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--input', type=Path, default=ROOT / 'performance/results/matrix')
    p.add_argument('--output', type=Path, default=ROOT / 'performance/RESULTS.md')
    args = p.parse_args()
    cases, overlay = defaultdict(list), defaultdict(list)
    for path in sorted(args.input.glob('*.json')):
        d = json.loads(path.read_text())
        if path.name.startswith('overlaybd-'):
            parts = path.stem.split('-')
            overlay[parts[1], parts[2], parts[3], parts[-1]].extend(d['rounds'])
        elif 'config' in d:
            c = d['config']
            cases[c['mib'], c['pages'], c['pattern'], c['mode']].extend(d['rounds'])
    lines = ['# checkpoint 性能测量', '',
             '由 `python3 performance/analyze.py` 根据保留的原始 JSON 生成。单位均为 ms，表内为中位数；“操作耗时”是串行阶段之和，排除测试串口、9p 轮询、启动和镜像制作。', '',
             '| 设备 / 应用修改页 / 分布 | 每组样本 | 优化前 | 优化后 | 降幅 | 优化后范围 |',
             '| --- | ---: | ---: | ---: | ---: | ---: |']
    for mib, pages, pattern in sorted({k[:3] for k in cases}):
        before, after = (cases[mib, pages, pattern, mode] for mode in ('before', 'after'))
        if not before or not after:
            continue
        a, b = median(r['operation_ms'] for r in before), median(r['operation_ms'] for r in after)
        vals = [r['operation_ms'] for r in after]
        lines.append(f'| {mib} MiB / {pages} / {pattern} | {len(before)} + {len(after)} | {a:.3f} | {b:.3f} | {(1-b/a)*100:.1f}% | {min(vals):.3f}–{max(vals):.3f} |')
    lines += ['', '## 32 MiB、64 页连续写：耗时分解', '',
              '实际封层还包含 ext4 元数据，因此修改页数大于应用修改页数。下面各项互不重叠；各项中位数之和不一定等于总耗时的中位数。', '',
              '| 阶段 | 优化前 | 优化后 |', '| --- | ---: | ---: |']
    phases = {
        'guest 撤销映射、冻结、写回': lambda r: r['prepare_ms'],
        'guest 安装新视图': lambda r: r['install_ms'],
        'guest 导出修改、断开、解冻': lambda r: sum(r[k] for k in ('dump_ms', 'detach_ms', 'thaw_ms')),
        '宿主持久存储适配器（含进程启动）': lambda r: r['host_ms']['storage'],
        '宿主新层绑定发布': lambda r: r['host_ms']['publish'],
        '宿主旧 writer 检查': lambda r: r['host_ms']['writer_check'],
        '宿主其余事务、设备切换、持久化': lambda r: r['host_ms']['begin'] + r['host_ms']['commit'] - sum(r['host_ms'][k] for k in ('storage', 'publish', 'writer_check')),
        '宿主运行时映射更新': lambda r: r['host_ms']['runtime_update'],
    }
    pair = [cases[32, 64, 'sequential', mode] for mode in ('before', 'after')]
    if all(pair):
        for name, f in phases.items():
            a, b = (median(f(r) for r in rows) for rows in pair)
            lines.append(f'| {name} | {a:.3f} | {b:.3f} |')
        lines += ['', '| 其他观测（不加入上述总和） | 优化前 | 优化后 |', '| --- | ---: | ---: |']
        for name, f in {
            '实际封层页数': lambda r: r['dirty_pages'],
            'checkpoint 写回字节': lambda r: r['checkpoint_write_bytes'],
            'guest 内 flush 次数': lambda r: r['checkpoint_flushes'],
            'QMP 请求总数': lambda r: sum(r['qmp_calls'].values()),
            '包含测试握手的暂停时间': lambda r: r['pause_wall_ms'],
            '恢复后首次读 4 MiB': lambda r: r['refault_ms'],
            '随后再次读 4 MiB': lambda r: r['warm_read_ms'],
            '恢复后事务收尾': lambda r: r['finish_after_resume_ms'],
        }.items():
            a, b = (median(f(r) for r in rows) for rows in pair)
            lines.append(f'| {name} | {a:.3f} | {b:.3f} |')
        lines += ['', '优化后的持久存储适配器内部计时（不含进程启动、退出及最终 manifest 持久化）：', '',
                  '| 内部阶段 | 中位数 |', '| --- | ---: |']
        for name in ('load', 'register', 'apply', 'save'):
            values = [r['storage_ms'][name] for r in pair[1] if name in r.get('storage_ms', {})]
            if values:
                lines.append(f'| {name} | {median(values):.3f} |')
    lines += ['', '## OverlayBD 存储后端参考', '',
              '重放对应样本中**相同的逻辑修改页及字节**，使用 release 构建的 OverlayBD `close_seal_and_reopen`、新 upper 与 restack。计入封层前同步、索引/trailer 同步、新 upper 与目录同步；分别测试 log 和 hybrid。**这里没有 guest 冻结、ublk、完整 VM 内存快照和 AgentENV 编排，不能将下表差值称为端到端 VM checkpoint overhead。**', '',
              '| 设备 / 应用修改页 / 分布 | 布局 | 样本数 | flush | seal | restack | 后端总计 |',
              '| --- | --- | ---: | ---: | ---: | ---: | ---: |']
    for (mib, pages, pattern, layout), rows in sorted(overlay.items()):
        vals = [median(r[k] for r in rows) for k in ('flush_ms', 'seal_ms', 'restack_ms', 'checkpoint_ms')]
        lines.append(f'| {mib} / {pages} / {pattern} | {layout} | {len(rows)} | ' + ' | '.join(f'{v:.3f}' for v in vals) + ' |')
    lines += ['', '原始数据、每轮阶段计时与 QMP 请求计数见 [results/matrix](results/matrix)。平台信息见 [environment.json](results/environment.json)。测试握手采用轮询，暂停墙钟数值包含这部分固定等待；应用暂停、完整 VM 保存和子 VM 启动不在本实验的操作计时中。', '']
    args.output.write_text('\n'.join(lines))


if __name__ == '__main__':
    main()
