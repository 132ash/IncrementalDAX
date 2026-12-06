#!/usr/bin/env python3
"""Render the measured M1.5 report only after formal acceptance completes."""
import json
from pathlib import Path
import statistics

EXPERIMENT=Path(__file__).resolve().parents[1]
RESULTS=EXPERIMENT/'results'


def read(path):
    return json.loads((RESULTS/path).read_text())


def main():
    before=read('phase1/fork-stages.json')['forks']
    after=read('phase3/fork-stages.json')['forks']
    ab=read('ab/fork-stages.json')['forks']
    budget_ab=read('budget-ab/fork-stages.json')['forks']
    current=read('phase3/comparison.json')
    original=read('m1-baseline/comparison.json')
    p3=read('regression/p3-lab.json')
    p4=read('phase3/p4-lab.json')
    validation=read('validation.json')
    assert p3['passed'] and p4['passed'] and validation['passed']
    def stage(rows,mode,generation,key):
        return statistics.median(r['total_ms'] if key=='total' else r['stages'][key]
            for r in rows if r['mode']==mode and r['generation']==generation)
    def metric(rows,prefix,mode='idax'):
        return next(r for r in rows if r['metric'].startswith(prefix))['medians'][mode]
    shares=[]
    for generation in ('early','late'):
        gap=sum(stage(before,m,generation,'total')-stage(before,m,generation,'capture_ms')
                for m in ('idax',))-stage(before,'overlaybd',generation,'total')+stage(before,'overlaybd',generation,'capture_ms')
        shares.append((stage(before,'idax',generation,'child_resume_vsock_thaw_ms')-
                       stage(before,'overlaybd',generation,'child_resume_vsock_thaw_ms'))/gap*100)
    legacy=[r for r in ab if r['round']==1]
    legacy_late_window=stage(legacy,'idax','late','child_load_window_ms')
    legacy_window_gap=legacy_late_window-stage(legacy,'idax','early','child_load_window_ms')
    legacy_post_gap=(stage(legacy,'idax','late','total')-stage(legacy,'idax','late','capture_ms')-
                     stage(legacy,'idax','early','total')+stage(legacy,'idax','early','capture_ms'))
    def restore_events(round_number,generation):
        return [e for r in budget_ab if r['round']==round_number and r['generation']==generation
                for c in r['children'] for e in c['intervals'] if e['event']=='child_restore_windows']
    def ms_range(round_number,generation,key):
        values=[e[key]/1e6 for e in restore_events(round_number,generation)]
        return f'{min(values):.2f}–{max(values):.2f}'
    windows=sorted({e['window_count'] for n in (1,2) for g in ('early','late') for e in restore_events(n,g)})
    old_pfn,new_pfn=[metric(r,'总物理 PFN') for r in (original,current)]
    old_cache,new_cache=[metric(r,'文件缓存 PFN') for r in (original,current)]
    old_overlay,new_overlay=[metric(r,'总物理 PFN','overlaybd') for r in (original,current)]
    old_cpu,new_cpu=[metric(r,'工具 CPU') for r in (original,current)]
    overlay_cpu=metric(current,'工具 CPU','overlaybd')
    labels=[('capture','capture_ms'),('1. parent_resume_thaw','parent_resume_thaw_ms'),
        ('2. child_storage_broker','child_storage_broker_ms'),('3. child_fc_launch_fd','child_fc_launch_fd_ms'),
        ('4. child_load_window','child_load_window_ms'),('5. child_resume_vsock_thaw','child_resume_vsock_thaw_ms'),
        ('6. child_envd_ready','child_envd_ready_ms'),('其他/API/调度余量','other_ms'),('三子全部就绪','total')]
    lines=['# IDAX / Firecracker Milestone 1.5（fork 时延优化）反馈报告','',
        '实验日期：2026-12-06，北京时间。按 Phase 1 → Phase 2 → Phase 3 执行；独立实验脚本、原始样本与结果位于本报告所在目录。',
        '', '## 1. Phase 1：优化前的逐阶段实测（ms）','',
        '| 子阶段 | IDAX early | IDAX late | OverlayBD early / late |',
        '| --- | ---: | ---: | ---: |']
    for label,key in labels:
        values=[stage(before,m,g,key) for m,g in [('idax','early'),('idax','late'),('overlaybd','early'),('overlaybd','late')]]
        lines.append(f'| {label} | {values[0]:.2f} | {values[1]:.2f} | {values[2]:.2f} / {values[3]:.2f} |')
    lines.extend(['',
        '表格取最后完成子分支的阶段时长，不把三子相加。三子存储、FD/窗口恢复和 VSOCK 等待在时间线上重叠；没有逐子完整恢复的隐性串行化。父恢复完成后才允许启动三子，这个安全顺序保留。第三项包含启动和 FD 登记，第四项包含 snapshot load 和窗口恢复；实际 FD 登记发生在 load 之后。',
        '', '[全部子分支起止区间](results/phase1/fork-stages.json) · [逐轮表](results/phase1/fork-stages.md)',
        '', '![优化前并发时间线](results/phase1/fork-waterfall.svg)', '',
        f'主要根因是 VSOCK 重连：恢复后第一次连接可能得到 transport ACK，却没有收到 helper 的 status 响应；原实现等待 1 秒 status timeout，再固定 sleep 50 ms。子分支重连覆盖 early/late 捕获后差距的 {shares[0]:.1f}% / {shares[1]:.1f}%。来源只从 4 个增至 8 个，FD 登记约 1–2 ms；三个 broker 的来源准备也实际并发，未改动这两条次要路径。',
        '',
        f'后续重连 A/B 的 legacy late 样本又暴露出 {legacy_late_window:.2f} ms 的 load/window 阶段，因此增加第二项定向实验：分开记录 hint 登记、VMA 映射和同步 EPT 预填，并固定 fast 重连，只改变预填预算。原恢复已有 16 MiB 上限，但预算内的同步缺页仍可能造成长尾；它不是对所有历史窗口无界预填。',
        '',
        f'进一步计时显示本工作负载的 window_count 取值为 {windows}，该阶段主要处理 source-only hints。16 MiB 预算样本的 early 同步预填为 {ms_range(1,"early","prefault_ns")} ms，hint 登记仅 {ms_range(1,"early","hint_ns")} ms；128 KiB 预算后预填为 {ms_range(2,"early","prefault_ns")} ms。late 的同步预填由 {ms_range(1,"late","prefault_ns")} ms 降为 {ms_range(2,"late","prefault_ns")} ms，元数据仍全部恢复。重连 A/B 中 late 捕获后比 early 多 {legacy_post_gap:.2f} ms，其中 load/window 差值为 {legacy_window_gap:.2f} ms；其他阶段抵消了部分差值。',
        '',
        '**历史 late 比 early 多约 810 ms 的边界：**旧 M1 没有这些子阶段时间戳，无法事后精确分摊。此次同轨迹观测中，late 捕获后的时间反而短于 early，未复现固定差值；重复实验出现重连秒级超时和窗口恢复长尾，两者均有新的阶段证据。不能把旧 810 ms 宣称为已被精确归因，也不能将其视为历史窗口数量线性增长的证明。',
        '', '## 2. Phase 2：定向优化与开关','',
        '- `scripts/broker.py`：仅在捕获后父/子重连时采用短尝试预算（20 ms 起步、最多 250 ms）和快速退避（2 ms 起步、最多 20 ms）。保留 30 秒重试截止时间，以及 status → restore-transaction（事务与 root generation 校验）→ thaw 的原安全协议。',
        '- `scripts/control.py`：握手超时可配置；握手失败立即关闭 reader/socket，防止短重试积累 FD。',
        '- `IDAX_VSOCK_RECONNECT=legacy|fast`：默认 `fast`，`legacy` 保留原 2 秒握手 / 1 秒 status / 50 ms 重试。冷启动连接仍使用原策略。`IDAX_FORK_TIMELINE` 是独立观测开关。',
        '- `src/firecracker/idax.rs` 与 broker：全部来源、窗口 VMA 和 hint 元数据照常恢复；同步 EPT 预填默认限制为整个 VM 共 128 KiB，其余页走原 KVM 按需缺页。`IDAX_RESTORE_PREFAULT_BYTES=16777216` 恢复原预算；参数必须页对齐且不超过 16 MiB，0 表示全部按需。',
        '- 其余代码只增加单调时钟观测、实验入口和汇总。内核、封层/FLUSH、RAM ZERO 导出和 guest helper 未改动。',
        '', '同一实验宿主机先 legacy 后 fast 的完整轨迹 A/B（ms）：','',
        '| 策略 | early 全部就绪 | late 全部就绪 | early 子 resume/thaw | late 子 resume/thaw |',
        '| --- | ---: | ---: | ---: | ---: |'])
    for n,policy in [(1,'legacy'),(2,'fast')]:
        rows=[r for r in ab if r['round']==n]
        values=[stage(rows,'idax',g,k) for k in ('total','child_resume_vsock_thaw_ms') for g in ('early','late')]
        lines.append('| '+policy+' | '+' | '.join(f'{v:.2f}' for v in values)+' |')
    lines.extend(['', '固定 fast 重连的预填预算 A/B（ms）：','',
        '| 预算 | early 全部就绪 | late 全部就绪 | early load/window | late load/window |',
        '| --- | ---: | ---: | ---: | ---: |'])
    for n,budget in [(1,'16 MiB'),(2,'128 KiB')]:
        rows=[r for r in budget_ab if r['round']==n]
        values=[stage(rows,'idax',g,k) for k in ('total','child_load_window_ms') for g in ('early','late')]
        lines.append('| '+budget+' | '+' | '.join(f'{v:.2f}' for v in values)+' |')
    lines.extend(['', '[逐子 hint / VMA / prefault 耗时与预算](results/budget-ab/fork-stages.json)。两次 A/B 均直接比较七条分支补丁与退出码；最终 PFN/CPU 等守底线指标采用正式四组对照。'])
    lines.extend(['','[A/B 原始区间与每次失败原因](results/ab/fork-stages.json)。A/B 用于归因；正式结论采用下面两轮交替对照。',
        '', '优化前 → 优化后两轮中位数（IDAX，ms）：','',
        '| 子阶段 | early 前 / 后 | late 前 / 后 |','| --- | ---: | ---: |'])
    for label,key in labels[1:7]:
        pairs=[' / '.join(f'{stage(rows,"idax",g,key):.2f}' for rows in (before,after)) for g in ('early','late')]
        lines.append(f'| {label} | {pairs[0]} | {pairs[1]} |')
    lines.extend(['','[优化后每轮、每个子分支的时间线](results/phase3/fork-stages.json)',
        '', '![优化后并发时间线](results/phase3/fork-waterfall.svg)',
        '', '## 3. Xarray #6992 正式两轮对照','',
        '四并发、七分支、每组 104 条原始命令；R1 OverlayBD→IDAX，R2 IDAX→OverlayBD，四组串行运行。2 GHz，KSM/pool/DAMON/GC 均关闭；同一 6.19.9 guest/host 内核、VMM/tools、2 vCPU/2 GiB，正文 O_DIRECT + durable FLUSH。两种镜像先准备，每组前只清空专用 L1 页缓存。',
        '', '| 指标 | OverlayBD R1 / R2 / 中位数 | M1 IDAX 中位数 | M1.5 IDAX R1 / R2 / 中位数 | M1.5 vs M1 | M1.5 vs OverlayBD |',
        '| --- | ---: | ---: | ---: | ---: | ---: |'])
    for row in current:
        if row['metric'].startswith('snapshot：') and 'save' not in row['metric']:continue
        old=next(x for x in original if x['metric']==row['metric'])['medians']['idax']
        new=row['medians']['idax'];baseline=row['medians']['overlaybd']
        samples=[' / '.join(f'{v:.2f}' for v in [*row['samples'][m],row['medians'][m]]) for m in ('overlaybd','idax')]
        lines.append(f"| {row['metric']} | {samples[0]} | {old:.2f} | {samples[1]} | {(new/old-1)*100:+.1f}% | {(new/baseline-1)*100:+.1f}% |")
    lines.extend(['',
        '[正式原始样本摘要](results/phase3/p4-lab.json) · [全部指标](results/phase3/comparison.json) · [M1 原始摘要](results/m1-baseline/p4-lab.json)',
        '', '![五阶段内存观测](results/phase3/memory-stages.svg)',
        '',
        'PFN 是 L1 宿主机服务进程与相关驻留 backing 的去重并集，五个采样点的最大值不是连续物理峰值，也不包含全部内核 slab/EPT；连续 cgroup memory.peak 单列。只有一个任务和每种模式两个样本，不作统计显著性推断，也不使用固定百分比门禁。',
        '',
        f'**与 M1 收益的核对：**IDAX 的 PFN 并集从 {old_pfn:.2f} 变为 {new_pfn:.2f} MiB（{(new_pfn/old_pfn-1)*100:+.1f}%），文件缓存从 {old_cache:.2f} 变为 {new_cache:.2f} MiB；本轮 OverlayBD PFN 从旧中位数 {old_overlay:.2f} 变为 {new_overlay:.2f} MiB，因此本轮相对节省为 {(1-new_pfn/new_overlay)*100:.1f}%。工具 CPU 为 {new_cpu:.2f} s，较 M1 {old_cpu:.2f} s 变化约 {(new_cpu/old_cpu-1)*100:+.2f}%，本轮相对 OverlayBD 为 {(new_cpu/overlay_cpu-1)*100:+.1f}%。这些是两样本观测，不能据此宣称收益比例绝对不变或 CPU 完全相等。',
        '', '## 4. 正确性和清理复核',''])
    reuse=next(s for s in p3['steps'] if s.get('report_then_reuse'))
    lines.extend([
        '- **PASS**：4 子共享新增 32 MiB 文件的全部 8192 页 PFN，逐页坐标与字节相符，分支写隔离。',
        '- **PASS**：snapshot → 删除父 → start snapshot；pause → stop → build_from_paused_state；二次快照。',
        f"- **PASS**：报告后复用 32 MiB，明确复用 {reuse['proven_reused_pages']} 页；恢复后字节正确。本轮显式 ZERO {reuse['zero_pages']} 页，跳过 ZERO 并正常保存 {reuse['skipped_zero_pages']} 页。",
        '- **PASS**：seal/root/ram 三个故障边界均终止且不发布快照；同盘 hardlink 保持 inode、删父可读，跨盘 EXDEV 拒绝且零复制。',
        '- **PASS**：7 分支最终补丁逐字节一致，104 条退出码和 22 个 pytest 输出路径的计数一致。原轨迹包含预期失败及未修复候选，PASS 表示回放一致。',
        '- **PASS**：每组删除后 FC/native/broker、ublk、来源 FD 零新增残留，服务 cgroup 清空并删除；外层 VM/临时盘清理，CPU/KSM 恢复。',
        '- **PASS**：真实 Unix socket 的失效 status/重试、校验失败不解冻、截止时间失败、FD 释放；RAM 报告后复用与非连续 image offset 定向测试。',
        '- **PASS**：`check_git_contents.py --all-history` 和新增交付文件 < 1 MiB；未增加 SHA256/产物哈希门禁。',
        '', '[P3 摘要](results/regression/p3-lab.json) · [逐页 PFN 证据](results/regression/evidence/index.json) · [验证记录](results/validation.json) · [清理记录](results/cleanup.json)',
        '', '## 5. 收口结论',''])
    for generation in ('early','late'):
        row=next(r for r in current if r['metric'].startswith(generation+' fork'))
        old=next(r for r in original if r['metric']==row['metric'])['medians']['idax']
        new=row['medians']['idax'];baseline=row['medians']['overlaybd']
        lines.append(f"{generation} fork 中位数由 M1 的 {old:.2f} ms 降至 {new:.2f} ms（{(new/old-1)*100:+.1f}%），本轮 OverlayBD 为 {baseline:.2f} ms（IDAX 为其 {new/baseline:.2f}×）。")
    early_capture_gap=stage(after,'idax','early','capture_ms')-stage(after,'overlaybd','early','capture_ms')
    early_gap=stage(after,'idax','early','total')-stage(after,'overlaybd','early','total')
    idax_post=stage(after,'idax','early','total')-stage(after,'idax','early','capture_ms')
    overlay_post=stage(after,'overlaybd','early','total')-stage(after,'overlaybd','early','capture_ms')
    lines.extend(['',
        f'early 的捕获后就绪段为 {idax_post:.2f} ms，本轮 OverlayBD 为 {overlay_post:.2f} ms；剩余端到端差距中 {early_capture_gap:.2f} ms（{early_capture_gap/early_gap*100:.1f}%）来自 capture。故本轮消除了恢复路径上的秒级等待，late 已优于基线，early 端到端仍未追平。进一步削减 early 差距需要单独评估 capture/handoff，而不是继续修改本轮已降至毫秒量级的窗口恢复。',
        '', '所有正确性检查通过；内存、保存、任务 CPU 的结论以以上实测值为准。复现命令及开关见 [README](README.md)。'])
    (EXPERIMENT/'report.md').write_text('\n'.join(lines)+'\n')


if __name__=='__main__':main()
