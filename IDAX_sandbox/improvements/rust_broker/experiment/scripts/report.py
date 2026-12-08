#!/usr/bin/env python3
"""Render the final Chinese report from the exported measurements."""
import csv
import json
from pathlib import Path
from statistics import median

ROOT=Path(__file__).resolve().parents[1]


def read(name):return list(csv.DictReader((ROOT/name).open()))
def f(value):return float(value)
def fmt(value):return f'{float(value):.2f}' if value not in (None,'') else '—'
def table(headers,rows):
    return ['| '+' | '.join(headers)+' |','| '+' | '.join(['---']*len(headers))+' |',
        *['| '+' | '.join(map(str,row))+' |' for row in rows],'']


def main():
    validation=json.loads((ROOT/'validation-final.json').read_text())
    checks=json.loads((ROOT/'checks-final.json').read_text())
    decision=json.loads((ROOT/'decision.json').read_text())
    assert validation['complete'] and checks['passed'],'final gates are not complete'
    runs=read('b1-runs.csv');medians=read('b1-medians.csv');comparisons=read('b1-comparison.csv')
    captures=read('b1-captures.csv');b2=read('b2-ablation.csv');generations=read('b3-generations.csv');selective=read('b3-selective.csv')
    def med(cell,variant,metric):return next(f(r['median']) for r in medians if (r['cell'],r['variant'],r['metric'])==(cell,variant,metric))
    def pair(cell,variant,metric):
        rows=sorted([r for r in runs if r['cell']==cell and r['variant']==variant],key=lambda r:r['round'])
        if not all(r[metric] for r in rows):return '—'
        return ' / '.join(fmt(r[metric]) for r in rows)+' / **'+fmt(median(f(r[metric]) for r in rows))+'**'
    lines=['# Rust broker 实现与受控验证报告','',
        '四阶段实现与测量已执行。正确性、O_DIRECT、进程/设备/来源 FD 清理门禁全部通过；性能结论逐项按本次实测给出。',
        ('严格的全部指标中位数零退化门槛通过。' if validation['zero_regression_measured'] else
         '**严格的全部指标中位数零退化门槛未完全达到。** 下文保留所有指标上升项和逐轮样本，不把两轮测量中的波动当作已经证明的统计等价。'),'',
        f'默认 `IDAX_BROKER_IMPL=rust`；`IDAX_NATIVE_COMBINED_START={decision["default"]}`。Python 对照脚本逐字节保留，两个后端使用同一 server/native/guest/VMM 构建。',
        '本轮未改写 `idaxfs/` 或 `baselines/AgentENV/`。新代码、生成器、补丁与实验均在 `IDAX_sandbox/`，外部 CLI/HTTP/SandboxBackend 接口保持一致。','',
        '## 验收结论','',
        'B1 的 24 次完整回放、B2 两轮启动消融、B3 的 24 代及 selective/full-suffix 四次对照均通过正确性检查。所有 Rust 观测点移除了 Python broker；三仓库总 PFN 与 cgroup 峰值下降，但独立 late 的 cgroup 峰值上升。',
        '核心初始化开销明显下降，三仓库 early 的 broker 内部 max 中位数为约 30–36 ms；外层 child_storage_broker 仍为约 91–97 ms，未达到整个区间 ≤40 ms 或减少 ≥95 ms 的目标。Sphinx/Prettier 的 early 与三仓库 late 都快于 Python；Xarray early 中位数仍较 Python 高约 5%。Sphinx late 尚未反超 OverlayBD。','']
    lines+=table(['工作负载','相对 Python 上升的指标','Python','Rust','变化'],
        [[r['cell'],r['metric'],fmt(r['python_broker']),fmt(r['rust_broker']),f'{f(r["vs_python_pct"]):+.2f}%']
         for r in comparisons if r['non_regression']=='False'])
    lines+=['这些是两轮中位数的精确差值，包含不足 1 MiB 的文件缓存变化；它们不等于已经证明的统计显著退化，但也不足以证明严格零退化。B3 历史对照同样有部分代数的 fork/GC 耗时上升，详见后文。','',
        '## 实现与生命周期','',
        '`src/agentenv/broker.rs` 实现每沙箱独立状态、生命周期和轻量诊断 listener；`broker_io.rs` 封装 SCM_RIGHTS、VSOCK、硬链接和 durable JSON；`broker_capture.rs` 实现 freeze/seal/root/handoff/drain/report-free/publish。正常请求直接进入进程内函数，诊断 socket 继续兼容既有 P2/P3/C1–C3 脚本。',
        '同步 I/O、flock、fsync、FD 传递和 VSOCK 事务都在 spawn_blocking 中执行。耗时 native 子进程仍使用 AgentENV 原有 capability-scoped launcher 和 kill_on_drop。GC hold 由阻塞任务持有；async 超时/取消不会提前释放它，丢失响应的冻结事务会显式 invalidate，不自动 thaw，也不重试 restore-transaction/thaw。',
        '接收 FD 先封装 OwnedFd，再检查 MSG_CTRUNC、数量上限、JSON 和错误响应；发送只读来源后释放父进程副本。native.log 的父进程副本随 command spawn 关闭。stop 先取消监听并关闭 guest，优雅 shutdown/wait native；强杀清理只在设备 (st_dev, st_ino) 仍匹配时 native-remove。',
        '捕获保留原有指标、故障注入、32 MiB 页复用探针、最多一个 preparation worker、先 join 再恢复 eager、最多三轮 drain 和 refs>0 的保守保留。来源与 bundle 坚持同文件系统 hardlink；EXDEV 无 copy fallback。',
        'GC 结束竞态：首个 combined-compact 的 C3 在已停止 runtime 上记录了 ENOENT。根因是正常 stop 后仍排队执行 Drop 清理，Registration 的 Arc 晚于 TempDir 删除。修复为停止时 quiesce，最后持有者注销前始终排除扫描；成功 stop 不再排队重复清理。活 runtime 丢根仍是错误，未放宽检查。对应单元测试和 combined/separate C1–C3 重跑均通过。','',
        '## Phase 2：合并启动与 ready pipe','',
        '`native-serve-hybrid DIR SIZE --block-root ROOT [QUEUES] [--ready-fd FD]` 在同一 native.lock 生命周期内初始化 Hybrid upper/radix 并进入服务，初次 global.json 直接写 ioEngine=2。原有 native-init-hybrid/native-serve 路径保留。生成器从只读 idaxfs 输入产生 build/native-support/native.rs，apply-storage.py 同步生成并刷新补丁。',
        '管道两端在父进程均为 CLOEXEC；通过 Command 的 stdin 文件动作把写端映射为子进程 fd 0，传入 --ready-fd 0。native 无 stdin 命令协议，stdout/stderr 仍写 native.log。这避免了多线程父进程临时清除 CLOEXEC 的继承窗口，也保留 posix_spawn。ublk.json 持久化且 control.sock 已监听后才写 bounded JSON 并关闭写端；broker 校验完整行及 EOF，30 秒截止，不再轮询就绪文件。','',
        f'默认值决策：`{decision["default"]}`。{decision["reason"]}','']
    lines+=table(['轮次','配置','start ms','early fork ms','broker 内部 max ms','clone max ms','init max ms','ready max ms','storage span max ms'],
        [[r['round'],r['variant'],fmt(r['start_ms']),fmt(r['fork_ms']),*[fmt(f(r[key])/1e6) for key in
          ('broker_process_start_max_ns','broker_clone_bundle_max_ns','broker_native_init_max_ns','broker_native_ready_max_ns','child_storage_broker_max_ns')]] for r in b2])
    lines+=['combined 的 init 指 native 内部初始化时间；ready 指从 spawn 到通知减去内部 init 的时间，另保留 combined_total_ns。旧 span 名称不变。',
        '`child_storage_broker` 原有区间包含 extra-drive/slot 准备与 join_all 恢复调度等待，不等于纯 broker 工作时间。Phase 1 三个 Rust broker 约同时在 39 ms 完成，但 storage span 可显示约 39/61/94 ms；报告同时保留内部与外部口径，没有移动事件边界来制造收益。','',
        '## B1：完整回放的时延','',
        'Socket 0 的 16 个物理核，2.0 GHz，KSM/pool/DAMON 关闭，IDAX_REPLAY_DRAIN_HEAD=1。每 cell 三配置两轮反序，计时前清 L1 页缓存；三仓库加无前置 snapshot 的独立 late，共 24 次七分支回放。所有分支补丁逐字节、退出码向量和测试计数由原有 equivalence 核对。',
        '表内顺序为 R1 / R2 / 中位数；单位 ms。','']
    cells=('b1-xarray','b1-sphinx','b1-prettier','b1-late')
    lines+=table(['工作负载','操作','OverlayBD','Python','Rust','Rust vs Python','Rust vs OBD'],
        [[cell,metric,*[pair(cell,v,metric) for v in ('overlaybd','python_broker','rust_broker')],
          f'{(med(cell,"rust_broker",metric)/med(cell,"python_broker",metric)-1)*100:+.2f}%',
          f'{(med(cell,"rust_broker",metric)/med(cell,"overlaybd",metric)-1)*100:+.2f}%']
          for cell in cells for metric in ('start_ms','early_fork_ms','late_fork_ms','snapshot_ms')
          if any(r['cell']==cell and r['metric']==metric for r in medians)])
    lines+=['![完整 fork 对照](b1-fork.svg)','',
        '捕获与子阶段中位数如下（ms）；完整字段和逐轮值见 [b1-captures.csv](b1-captures.csv)。','']
    lines+=table(['工作负载','操作','配置','capture','storage max','broker 内部 max','child start/resume max','envd ready max'],
        [[cell,op,variant,*[fmt(median(f(r[key])/1e6 for r in group if r.get(key))) if any(r.get(key) for r in group) else '—'
          for key in ('capture_ns','child_storage_broker_max_ns','broker_process_start_max_ns','child_start_resume_max_ns','child_envd_ready_max_ns')]]
         for cell in cells for op in ('early-fork','late-fork') for variant in ('overlaybd','python_broker','rust_broker')
         if (group:=[r for r in captures if (r['cell'],r['operation'],r['variant'])==(cell,op,variant)])])
    targets=[]
    for cell in cells:
        for op in ('early-fork','late-fork'):
            vals={v:median(f(r['child_storage_broker_max_ns'])/1e6 for r in captures if (r['cell'],r['operation'],r['variant'])==(cell,op,v)) for v in ('python_broker','rust_broker')}
            gain=vals['python_broker']-vals['rust_broker'];targets.append([cell,op,fmt(vals['python_broker']),fmt(vals['rust_broker']),fmt(gain),'是' if gain>=95 else '否','是' if vals['rust_broker']<=40 else '否'])
    lines+=table(['工作负载','操作','Python storage ms','Rust storage ms','减少 ms','达到减少 95 ms','达到 ≤40 ms'],targets)
    lines+=['### Xarray early 的时间线核查','',
        'Xarray 的 early 中位数没有随 broker 初始化同步下降。下面保留两轮 Python/Rust 的完整阶段；这些区间存在重叠，不能直接相加。第二轮 Rust 的 capture 和 broker 内部耗时较短，而 VSOCK 重连、子启动及 envd 就绪更慢。',
        '重连仍使用原 fast 策略（20→250 ms timeout、2→20 ms backoff），只对只读 status 的 transport reset 重连。失败阶段和每次尝试耗时保存在 [b1-reconnects.csv](b1-reconnects.csv)。本轮证据定位了耗时区间，尚不足以认定 socket timeout 实现或某个调度因素是根因；没有据此更改协议或删除慢样本。','']
    lines+=table(['轮次','配置','early wall','capture','broker 内部 max','FC launch max','VSOCK connect max','start/resume max','envd max'],
        [[r['round'],r['variant'],*[fmt(f(r[key])/1e6) for key in
          ('fork_wall_ns','capture_ns','broker_process_start_max_ns','child_fc_launch_max_ns',
           'broker_vsock_connect_max_ns','child_start_resume_max_ns','child_envd_ready_max_ns')]]
         for r in captures if r['cell']=='b1-xarray' and r['operation']=='early-fork' and r['variant']!='overlaybd'])
    lines+=['## B1：内存与工具执行','',
        'PFN 是服务进程映射与 backing 页的去重并集，文件缓存另列；不是物理机整机 RSS。cgroup peak 包含可记账内核内存；积分沿用从 start 到最终任务观测的原口径，包含轨迹安装、PFN 采样和分支退休。所有 Rust 观测点的 Python broker 进程数为 0；Python 对照的实际进程数在 b1-runs.csv 中保留。','']
    lines+=table(['工作负载','指标','OverlayBD','Python','Rust','Rust vs Python'],
        [[cell,metric,*[pair(cell,v,metric) for v in ('overlaybd','python_broker','rust_broker')],
          f'{(med(cell,"rust_broker",metric)/med(cell,"python_broker",metric)-1)*100:+.2f}%']
         for cell in cells for metric in ('pfn_mib','file_cache_mib','cgroup_peak_mib','memory_integral_gib_s','tool_cpu_s','tool_wall_s')])
    lines+=['![PFN 与 cgroup peak](b1-memory.svg)','',
        '移除解释器并不保证所有整程指标单调下降：缓存驻留、native/RAM 后备页、工具执行时间和测量间隔仍会影响峰值与积分。本次观测的每个指标上升项都列入 validation-final.json；不将两轮噪声解释为已经证明的零退化。','',
        'Sphinx 的工具退化信号包含 fork 前 trace_cpp_parser 的执行波动，所有样本仍保留在工具 CPU/wall 汇总中；分段数据见 [b1-tools.csv](b1-tools.csv)。这不能用来排除 broker 对整程指标的影响。','']
    lines+=table(['Sphinx 轮次','配置','trace_cpp_parser CPU s','trace_cpp_parser wall s'],
        [[r['round'],r['variant'],fmt(r['cpu_s']),fmt(r['wall_s'])] for r in read('b1-tools.csv')
         if r['cell']=='b1-sphinx' and r['variant']!='overlaybd' and r['segment']=='trace_cpp_parser'])
    lines+=[
        '## B3：12 代活链与选择性压缩','',
        '同一既有 F2 workload，Native GC + Selective Compact，12 代 × 2 轮；保留正文 PFN、整体 PFN、native 磁盘、索引和 fork/GC 步进时间。原脚本与汇总门禁共同检查每代 4096/4096 热页共享、退休 pin=0 和零 GC 错误。','']
    tail=[r for r in generations if int(r['generation'])>=7]
    ranges={key:f'{min(f(r[key]) for r in tail):.2f}–{max(f(r[key]) for r in tail):.2f}'
        for key in ('native_disk_mib','body_pfn_mib','gc_step_median_ms','gc_step_max_ms')}
    lines+=[f'两轮第 7–12 代 native 磁盘占用为 {ranges["native_disk_mib"]} MiB，正文 PFN 为 {ranges["body_pfn_mib"]} MiB，保持有界；GC 单步中位数为 {ranges["gc_step_median_ms"]} ms，逐代最大值为 {ranges["gc_step_max_ms"]} ms。','']
    lines+=table(['轮次','代','native disk MiB','body PFN MiB','sources/nodes','fork ms','GC median/max ms','共享页','retired pins'],
        [[r['round'],r['generation'],fmt(r['native_disk_mib']),fmt(r['body_pfn_mib']),r['live_sources']+'/'+r['live_nodes'],
          fmt(r['fork_ms']),fmt(r['gc_step_median_ms'])+'/'+fmt(r['gc_step_max_ms']),r['shared_pages']+'/'+r['pages'],r['pinned_retired_bindings']] for r in generations])
    lines+=table(['轮次','策略','复制 MiB','热页重复 MiB','old/new 热页共享','新子热页共享','capture ms'],
        [[r['round'],r['variant'],fmt(r['copied_mib']),fmt(r['hot_duplicate_mib']),r['old_new_hot_shared_pages'],r['new_hot_shared_pages'],fmt(r['capture_ms'])] for r in selective])
    lines+=['Selective 两轮均保持 0 MiB 热页重复，并保留 old/new 的全部 16384 页共享；Full-Suffix 两轮均增加 64 MiB 热页重复，old/new 共享为 0。两种策略的新子之间仍全部共享。这与既有选择性压缩语义一致。','']
    lines+=['![12 代资源与延迟曲线](b3-convergence.svg)','']
    if (ROOT/'b3-comparison.csv').exists():
        lines+=['与 fork_compact 已保存的 Python F2 两轮逐代中位数对照见 [b3-comparison.csv](b3-comparison.csv)。这是同负载/锁频条件的历史参考，构建和运行时点不同，不能替代同二进制新跑的统计零退化证明。以下表格保留 fork 和 GC 步进的全部逐代变化。','']
        lines+=table(['代','指标','历史 Python','Rust','变化'],
            [[r['generation'],r['metric'],fmt(r['python_historical']),fmt(r['rust']),fmt(r['delta_pct'])+'%']
             for r in read('b3-comparison.csv') if r['metric'] in ('fork_ms','gc_step_median_ms')])
    lines+=['## 验证与复现','',f'本地 Rust 单元测试 **{checks["local_rust_tests"]} PASS**；原有 fork_compact.py 6 PASS；source_identity.py 的同 inode、删父后字节、EXDEV 拒绝均 PASS。两个 apply 脚本连续两次重放后，生成源码和补丁字节完全一致。server/idax-native 使用 --release --locked --offline 构建。','']
    lines+=table(['验证单元','结果','证据'],[[r['cell'],'PASS' if r['passed'] else 'FAIL',f'`{r["run"]}`'] for r in validation['suites']])
    lines+=['完整命令见 [README](README.md)，机器可读门禁见 [validation-final.json](validation-final.json) 与 [checks-final.json](checks-final.json)。checks 保存二进制 SHA-256、tools 版本、幂等性、现有 index 与包含全部拟交付改动的临时 index 检查；未更改用户暂存区。所有入库候选文件严格小于 1 MiB，原始 runs 被忽略。','',
        '首轮 phase1-p2 因原有本地 registry 未启动而失败，尚未创建沙箱；启动原容器后在新目录重跑。combined-compact 的 GC 生命周期失败及修复后结果均保留。B1 的前缀异常若存在，仅按既有规则在 fork 计时之前排除，完整列表位于 validation-final.json；没有筛除已计时的异常值。','',
        '性能目标是否达成以本报告和 CSV 为准；正确性通过不等于全部延迟/内存目标达成。']
    formatted=[]
    for line in lines:
        if formatted and line and formatted[-1] and not line.startswith('|') and not formatted[-1].startswith('|'):
            formatted.append('')
        formatted.append(line)
    (ROOT/'report.md').write_text('\n'.join(formatted)+'\n')


if __name__=='__main__':main()
