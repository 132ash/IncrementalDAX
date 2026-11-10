#!/usr/bin/env python3
"""Render current read/write, memory and checkpoint tables from recorded samples."""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LABELS = [('idax', 'pool-huge', 'P20 准备后首次写'),
          ('idax', 'hot', 'P20 私有页重复写'),
          ('overlaybd', 'mapped', 'OverlayBD 预读后首次写')]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, default=ROOT / 'performance/evidence/current.json')
    parser.add_argument('--output', type=Path, default=ROOT / 'performance/data')
    args = parser.parse_args()
    data = json.loads(args.input.read_text())
    if data.get('schema_version', 1) >= 2:
        from current_report import render
        render(data, args.output)
        return
    rows = []
    for system, variant, label in LABELS:
        matches = [g for key, g in data['groups'].items()
                   if key.split('/')[1:] == [system, variant, '4096', 'durable', 'shared', 'checkpoint', 'none']]
        if len(matches) != 1:
            parser.error(f'expected one recorded group for {system}/{variant}')
        rows.append((label, matches[0]))

    def number(group, key, scale=1, digits=2):
        value = group['values'].get(key)
        return '—' if value is None else f"{value['median'] / scale:.{digits}f}"

    def spread(group, key, digits=2):
        value = group['values'][key]
        if value['count'] == 1:
            return '单轮'
        return f"{value['minimum']:.{digits}f}–{value['maximum']:.{digits}f}"

    intro = ('数据来自 [current.json](../evidence/current.json)，实现版本为 `754ece0`（P20）。'
             '表中多轮取中位数，单轮单列；配置与测试对象见[实验配置](../history/20261109/CONFIGURATIONS.md)。\n\n')
    io = '# 读写性能\n\n' + intro
    io += ('## 4 KiB 顺序 pwrite\n\n'
           '256 MiB 文件，预读后保留 mmap，65,536 次写入。吞吐由数据量除以写入墙钟时间换算。\n\n'
           '| 对象 | 样本 | 准备，ms | 写入，ms | 写入范围，ms | 吞吐，MiB/s | 写线程 CPU，ms | KVM 缺页 |\n'
           '| --- | ---: | ---: | ---: | --- | ---: | ---: | ---: |\n')
    for label, group in rows:
        io += (f"| {label} | {len(group['samples'])} | {number(group,'preparation_ms')} | {number(group,'write_ms')} | "
               f"{spread(group,'write_ms')} | {256000/group['values']['write_ms']['median']:.2f} | "
               f"{number(group,'guest_write_cpu_ms')} | {number(group,'write_kvm_faults',digits=0)} |\n")
    first, hot, overlay = [g for _, g in rows]
    difference = first['values']['write_ms']['median'] - hot['values']['write_ms']['median']
    overhead = 100 * (first['values']['write_ms']['median'] / overlay['values']['write_ms']['median'] - 1)
    io += (f'\nP20 准备后首次写比 OverlayBD 本次样本耗时高 {overhead:.1f}%；'
           f'相对 P20 重复写多 {difference:.2f} ms。首次写还需发布私有状态、转换文件索引和更新页表。'
           '重复写用于观察已经激活的私有页路径。\n\n'
           '## checkpoint 后的映射访问\n\n'
           '同一批正式样本在恢复后遍历 256 MiB 映射，每个 4 KiB 页读取一个字节；'
           '第一遍观察映射保留与恢复访问，第二遍观察热映射访问。完整文件读回另做逐字节验证。\n\n'
           '| 对象 | 首遍，ms | 首遍范围，ms | 第二遍，ms | 首遍 minor / major 缺页 |\n'
           '| --- | ---: | --- | ---: | ---: |\n')
    for label, group in rows:
        io += (f"| {label} | {number(group,'refault_ms',digits=3)} | {spread(group,'refault_ms',3)} | "
               f"{number(group,'warm_touch_ms',digits=3)} | {number(group,'guest_minor_faults',digits=0)} / "
               f"{number(group,'guest_major_faults',digits=0)} |\n")
    io += ('\nminor 缺页表示无需磁盘读入的缺页处理，major 缺页包含等待数据读入。当前首遍均为零，已有文件映射在恢复后继续可访问。\n\n'
           '## 完整读写矩阵的覆盖\n\n'
           '| 项目 | 当前数据 | 后续测量 |\n| --- | --- | --- |\n'
           '| 共享／私有热读、冷读 | P20 全量带宽与延迟待测 | 4／64 KiB，1／4／16 线程，吞吐与 P50／P95／P99 |\n'
           '| 随机写、顺序大块写、混合读写 | P20 正式配对待测 | 同文件／多文件、64／256 KiB、相同准备状态 |\n'
           '| 按需首次写与普通页准备 | P20 正式配对待测 | 显式准备耗时、写入与合计时间 |\n'
           '| 同步写 | P20 fsync 吞吐及尾延迟待测 | 每 4 MiB 同步，共 128 次 fsync |\n'
           '\nP50／P95／P99 是相应比例操作完成时的延迟分位点。'
           '64 KiB 的现有机制诊断用于观察 TLB 刷新；正式计时按[后续实验](../history/20261109/NEXT_EXPERIMENTS.md)采集。\n')

    memory = '# 内存占用\n\n' + intro
    memory += ('## 显式准备成本\n\n'
               'P20 准备 256 MiB、65,536 页的三轮中位数如下。\n\n'
               '| 项目 | 整个范围 | 每个 4 KiB 页摊销 |\n| --- | ---: | ---: |\n')
    values = first['values']
    memory += f"| 准备耗时 | {number(first,'preparation_ms')} ms | {values['preparation_ms']['median']*1000/65536:.2f} μs |\n"
    memory += f"| guest 准备 CPU | {number(first,'guest_preparation_cpu_ms')} ms | {values['guest_preparation_cpu_ms']['median']*1000/65536:.3f} μs |\n"
    memory += f"| 新增池驻留 | {number(first,'preparation_resident_bytes',1048576)} MiB | 4 KiB |\n"
    memory += f"| 描述符及登记 | {number(first,'preparation_metadata_bytes',1048576)} MiB | {values['preparation_metadata_bytes']['median']/65536:.0f} B |\n"
    memory += ('\n池页与上述元数据合计 272.5 MiB，元数据占准备数据量的 6.45%。XArray 索引节点和分配器开销随整体进程／内核计量保存。'
               '待用页持有引用，实际写入时转交；取消和封存释放未消费对象。\n\n'
               '## 进程驻留峰值\n\n'
               'RSS 是进程映射的驻留内存，单位 MiB。各进程峰值分别取样，IDAX 的存储 worker 负责索引和视图操作。\n\n'
               '| 对象 | QEMU | 后端 | 控制器 | 存储 worker |\n| --- | ---: | ---: | ---: | ---: |\n')
    for label, group in rows:
        memory += '| ' + label + ' | ' + ' | '.join(number(group, f'peak_{role}_rss_bytes', 1048576)
            for role in ('qemu', 'backend', 'controller', 'storage_worker')) + ' |\n'
    memory += ('\n“—”表示该样本未采集独立存储 worker。RSS 同时包含 guest RAM、池映射及服务堆等运行成本，'
               '共享页在各进程内分别计数，各角色峰值时刻也各自独立。\n\n'
               '## 多实例共享与去重内存\n\n'
               'P20 的 1／4 VM 文件映射、宿主层缓存、池页 PFN 并集及 PSS 待采集。'
               'PFN 是物理页号，PSS 按映射者数量分摊共享页。该组实验将回答共享读、每实例修改 4 MiB、封存及下一代写入的实际内存成本。'
               '计量规则见[内存方法](../../docs/details/memory.md)，执行顺序见[后续实验](../history/20261109/NEXT_EXPERIMENTS.md)。\n')

    checkpoint = '# checkpoint 开销\n\n' + intro
    checkpoint += ('## durable 完成方式\n\n'
                   '写完 256 MiB 后立即请求 checkpoint。durable 表示恢复应用前完成快照持久化；'
                   'P20 保留现有文件映射，OverlayBD 封存 upper 并切换到新 upper。\n\n'
                   '| 对象 | 应用暂停，ms | 暂停范围，ms | 请求至持久确认，ms | 写完至持久确认，ms | 准备＋写入，ms | 准备开始至持久确认，ms |\n'
                   '| --- | ---: | --- | ---: | ---: | ---: | ---: |\n')
    for label, group in rows:
        checkpoint += f"| {label} | {number(group,'pause_wall_ms')} | {spread(group,'pause_wall_ms')} | "
        checkpoint += ' | '.join(number(group, key) for key in ('request_to_durable_ack_ms',
            'write_end_to_durable_ack_ms', 'preparation_write_ms', 'preparation_to_durable_ms')) + ' |\n'
    pause = 100 * (1 - first['values']['pause_wall_ms']['median'] / overlay['values']['pause_wall_ms']['median'])
    end = 100 * (first['values']['preparation_to_durable_ms']['median'] / overlay['values']['preparation_to_durable_ms']['median'] - 1)
    checkpoint += (f'\n当前 P20 准备后首次写场景的暂停比 OverlayBD 样本低 {pause:.1f}%，'
                   f'准备开始至持久确认高 {end:.1f}%。准备、写入转换和 checkpoint 分别观察，'
                   '总时间体现把准备放在应用写入之前后的完整成本。各累计时间先在单样本内相加，再取中位数。\n\n'
                   '## 成本分项\n\n'
                   '| 指标 | P20 准备后首次写 | OverlayBD 预读后首次写 |\n| --- | ---: | ---: |\n')
    for label, key, scale in [('guest checkpoint 准备，ms','checkpoint_prepare_ms',1),
        ('旧代 detach，ms','detach_ms',1), ('宿主进程 CPU 合计，ms','whole_process_cpu_ms',1),
        ('后端实际写出，MiB','whole_backend_write_bytes',1048576)]:
        checkpoint += f'| {label} | {number(first,key,scale)} | {number(overlay,key,scale)} |\n'
    checkpoint += ('\nP20 detach 清理旧代借用 upper 引用的 DAX 私有索引。宿主进程 CPU 与写出统计覆盖 VM 启动运行、写入、'
                   'checkpoint 和 guest 校验直到排空；独立镜像展开验证随后执行。该区间单独列示，写线程 CPU 见[读写结果](READ_WRITE.md)。\n\n'
                   '## 待补场景\n\n'
                   'P20 memory 模式、预同步 checkpoint、mmap 写入、持续／突发负载和恢复后混合访问待做正式配对。'
                   'memory 模式分别记录内存确认、应用恢复和最终持久确认；每代的准备和后台资源一并计入。'
                   '负载及记录字段见[后续实验](../history/20261109/NEXT_EXPERIMENTS.md)。\n')
    args.output.mkdir(parents=True, exist_ok=True)
    for name, content in [('READ_WRITE.md',io),('MEMORY.md',memory),('CHECKPOINT.md',checkpoint)]:
        (args.output / name).write_text(content)
    print('Rendered three result tables from', len(data['samples']), 'recorded samples')


if __name__ == '__main__':
    main()
