"""Render the repository comparison tables from the recomputed measurements."""
from pathlib import Path


def render(report, destination):
    groups=report['groups']
    tasks=[('Prettier #6604','prettier-6604-single'),('Sphinx #7590','sphinx-7590-single'),
           ('Xarray #6992','xarray-6992-single')]
    branch='xarray-6992-early'
    assert all(len(groups[g]['pairs'])==2 for _,g in [*tasks,('branch',branch)])
    assert len(report['action_audits'])==16 and sum(a['actions'] for a in report['action_audits'])==680
    assert len(report['artifact_checks'])==14 and all(a['byte_equal'] for a in report['artifact_checks'])
    assert sum(len(a['expected_exit_mismatches']) for a in report['action_audits'])==6
    def value(group,key):return groups[group]['metrics'][key]
    def pair(group,key,scale=1):
        m=value(group,key)
        return f"{m['idax_median']/scale:.3f} / {m['overlaybd_median']/scale:.3f}"
    def change(group,key):
        return f"{(value(group,key)['paired_ratio']-1)*100:+.1f}%"
    def table(header,rows):
        return '\n'.join(['| '+' | '.join(header)+' |','| '+' | '.join(['---']*len(header))+' |',
                          *['| '+' | '.join(map(str,row))+' |' for row in rows]])
    lines=['# IDAX C1 与 OverlayBD：真实 Agent 轨迹及性能对比',
        '', '日期：2026-11-30。IDAX 为 checkpoint 优化最终 C1。主结论以本次完整 Agent 重放为依据；已有 C1 读写与 checkpoint 数据从原始记录重算，并只保留同批、同轮的完整 C1/OverlayBD 配对。',
        '', '**三条单实例真实轨迹的任务耗时接近，IDAX 的 checkpoint 更快，但没有观察到普遍的单实例内存优势。多分支共享有明显内存收益，热范围预建仍影响 VM 恢复时延。**',
        '', table(['真实场景','任务墙钟，s：IDAX / O','配对时间变化','PFN 内存，MiB：IDAX / O','配对内存变化'],
            [[label,pair(group,'total_ms',1000),change(group,'total_ms'),pair(group,'memory_mib'),change(group,'memory_mib')]
             for label,group in [*tasks,('Xarray：父 + 三个不同 early 分支',branch)]]),
        '', '每项新场景两对，按 C1→O、O→C1 交替顺序。变化列是每对比值的中位数；正值表示 IDAX 更慢或占用更多。两轮用于补齐场景和判断量级，不用于宣称统计显著性或尾延迟。',
        '', '任务以运行完成为结束：单实例包含轨迹要求的最终 checkpoint，分支任务到全部后缀完成。退出和资源清理时延不参与性能比较；执行墙钟、CPU 和 GiB·s 均按运行区间评价。',
        '', '![真实轨迹的 IDAX/OverlayBD 配对比值，散点为两对原始结果](data/20261130-agent-comparison/comparison.svg)',
        '', '## 1. 实验设置与覆盖',
        '', table(['项目','设置'],[
            ['物理宿主','Xeon Platinum 8562Y+，128 逻辑 CPU，约 503 GiB RAM，swap=0，Linux 6.19.9+；PERC H755 / LVM / ext4'],
            ['隔离测量宿主 L1','24 vCPU / 24 GiB，6.19.9-idax-native-host；外层 CPU 0,2,…,46'],
            ['每台被测 L2','4 vCPU / 3 GiB；QEMU 8.2.2 与项目设备；同一 basic 内核；KSM 关闭'],
            ['CPU 分配','四 VM 使用既有互不重叠的 vCPU 分区；控制线程/后端使用 L1 CPU 16–23；Python 控制器使用 0–23'],
            ['存储与持久化','相同 6 GiB ext4 任务盘；ublk 单队列、4 MiB 缓冲；两侧正文 O_DIRECT、durable FLUSH/FUA；私有写走同一持久层'],
            ['IDAX 配置','prepared-binary、envelope bindings、adaptive、512 KiB 共享资格门槛、64 KiB 提示；prepare=off、fanout=auto、RAM writeback=on、retirement=auto'],
            ['真实轨迹输入','既有 Prettier/Sphinx/Xarray 镜像及原始 ext4 布局；未为本次命令重新布局或训练；清单 heat 为空'],
            ['内存回收','两侧 page_reporting_order=9（2 MiB）；工具结束后来源回收、控制器 trim；等待 3 s 后测 PFN'],
            ['冷态与样本','每个样本新建 L2；定向释放 base.data 和 IDAX 清单缓存，mincore 核对为 0；样本内保留自然缓存；同一场景复用 L1'],
            ['版本核对','guest 内核、QEMU、两后端及核心 catalog/memory 模块与 build/checkpoint-latency-c1 逐字节一致；新增的是重放及计量入口']]),
        '', '新轨迹来自 [固定输入](../benchmarks/fixtures/sparse-agent/README.md) 和 `motivation/experiments/exp3-RL-fork` 的实际采样命令，逐条文本核对一致。保留错误解释器、依赖缺失、失败测试、搜索、源码修改和验证动作，不按退出码筛掉失败探索。',
        '', table(['本次场景','实际执行内容','样本'],[
            ['Prettier 单实例','29 个原始动作，五段完整 backbone；每动作后一次普通 checkpoint，共 29 次','2 对 / 4 样本'],
            ['Sphinx 单实例','35 个原始动作，五段完整 backbone；35 次普通 checkpoint','2 对 / 4 样本'],
            ['Xarray 单实例','35 个原始动作，五段完整 backbone；35 次普通 checkpoint','2 对 / 4 样本'],
            ['Xarray early 分支','前 13 个真实动作，12 次普通 checkpoint + 一次完整保存；父继续剩余 22 个动作，三个 child 分别重放原 early_1/2/3 的 12 个动作','2 对 / 4 样本']]),
        '', 'early 分支使用原轨迹图的共同前缀和不同后缀；后缀阶段不插入普通 checkpoint。单实例与分支场景的总时间分别解释。这里测量文件系统和 VM 执行路径，没有在线模型推理、网络镜像拉取、GPU 竞争或生产调度分布。',
        '', '已有数据覆盖更充分的项目不重复运行：C1/OverlayBD 的固定 Xarray 工具组 8 对、合成 4 MiB 写集 9 对、256 MiB 写集 5 对、统一读 9 对、写与 fsync 9 对。旧 C0/C1 报告有两条不完整的 C1/O 配对，本总结列为 unpaired，不参与中位数。',
        '', '## 2. 计时与内存口径',
        '', '- 启动：读取清单之前到文件系统 ready；任务 ready 另含真实环境/PID namespace 设置。首工具完成从相同启动起点连续计时。',
        '- 单实例任务墙钟：启动到第 29/35 个动作后的最终普通 checkpoint 完成；不含之后的 3 s 页报告观察、产物读取和退出。工具累计包含控制通道往返。',
        '- 普通 checkpoint：freeze、持久封层、变化处理、thaw 和来源退休。完整分支 ready：最终保存开始到父及三个 child 全部 thaw。后缀取四 VM 全部完成的墙钟。',
        '- PFN 内存：QEMU、后端、控制器/辅助进程、来源正文/索引、快照及相关 backing 的物理页并集；共享页只算一次。它是工具结束并等待 3 s 后的驻留量。',
        '- 峰值：新轨迹使用执行结束相位的 cgroup memory.peak；旧组沿用原样本峰值。cgroup 包含其归属的内核内存，PFN 覆盖某些 cgroup 外 backing，两种口径不能相加，峰值也不必大于 PFN 并集。',
        '- GiB·s：100 ms cgroup memory.current 趋势在实际执行起止点内插值并积分，不含 3 s 观察窗口；它不是连续 PFN 积分。CPU 为执行段 cgroup CPU 总和，多核累计。',
        '- 表中绝对值分别取完整配对集合的中位数，变化/比值先逐对计算再取中位数。分项中位数不保证相加等于总时间。所有原始值、范围和路径见 CSV/JSON。',
        '', '## 3. 完整单实例轨迹',
        '', '以下单元格均为 **IDAX / OverlayBD**。',
        '', table(['指标',*[label for label,group in tasks]],[
            [label,*[pair(group,key,scale) for _,group in tasks]]
            for label,key,scale in [
                ('启动，s','startup_ms',1000),('任务环境 ready，s','task_ready_ms',1000),
                ('首工具完成，s','first_tool_ms',1000),('工具累计，s','parent_tools_ms',1000),
                ('普通 checkpoint 累计，ms','ordinary_ms',1),('单次 checkpoint 中位数，ms','checkpoint_median_ms',1),
                ('每轨迹最慢 checkpoint，ms','checkpoint_max_ms',1),('任务墙钟，s','total_ms',1000),
                ('结束后 PFN，MiB','memory_mib',1),('执行峰值，MiB','peak_mib',1),
                ('执行内存积分，GiB·s','cgroup_gib_seconds',1),('执行 CPU，core-s','cpu_ms',1000),
                ('新增数据/索引层分配，MiB','layer_allocated_mib',1)]]),
        '', '“单次 checkpoint 中位数”先在每条轨迹内取中位数，再在两轮间取中位数；最慢项同理。新增层分配统计观测文件中的非 base.data/base.index 层，按 inode 去重，不含共同基础镜像、RAM 与 guest-root 快照。',
        '', table(['任务','IDAX 两轮墙钟范围，s','O 两轮墙钟范围，s','IDAX PFN 范围，MiB','O PFN 范围，MiB'],[
            [label,f"{value(g,'total_ms')['idax_min']/1000:.3f}–{value(g,'total_ms')['idax_max']/1000:.3f}",
             f"{value(g,'total_ms')['overlaybd_min']/1000:.3f}–{value(g,'total_ms')['overlaybd_max']/1000:.3f}",
             f"{value(g,'memory_mib')['idax_min']:.3f}–{value(g,'memory_mib')['idax_max']:.3f}",
             f"{value(g,'memory_mib')['overlaybd_min']:.3f}–{value(g,'memory_mib')['overlaybd_max']:.3f}"] for label,g in tasks]),
        '', 'Prettier 的两轮驻留量有可见变化，宜按范围理解；当前两轮结果不支持稳定的单实例内存节省结论。Xarray 与 Sphinx 的 checkpoint 收益抵消了部分启动/工具开销，但没有转化为明显的整任务加速。',
        '', '各真实阶段的工具累计时间如下，单位 ms；逐命令数据在 [tools.csv](data/20261130-agent-comparison/summary/tools.csv)。',
        '', table(['任务','阶段','IDAX','OverlayBD','配对变化'],[
            [label,key[:-3],f"{value(g,key)['idax_median']:.3f}",f"{value(g,key)['overlaybd_median']:.3f}",change(g,key)]
            for label,g in tasks for key in ['read_repo_ms',
                'read_typescript_ms' if 'prettier' in g else 'trace_cpp_parser_ms' if 'sphinx' in g else 'trace_index_state_ms',
                'core_patch_ms','core_verify_ms','backbone_finish_ms']]),
        '', '## 4. 真实 Xarray 分支：父 VM + 三个不同 child',
        '', table(['指标','IDAX','OverlayBD','配对变化'],[
            [label,f"{value(branch,key)['idax_median']/scale:.3f}",f"{value(branch,key)['overlaybd_median']/scale:.3f}",change(branch,key)]
            for label,key,scale in [
                ('启动，s','startup_ms',1000),('共同前缀工具，s','parent_tools_ms',1000),
                ('12 次普通 checkpoint 累计，ms','ordinary_ms',1),('最终完整保存，ms','save_ms',1),
                ('三个 child 并行恢复，ms','restore_ms',1),('完整 ready，ms','ready_ms',1),
                ('最慢 child 首个真实动作，ms','child_first_ms',1),('全部后缀，s','suffix_ms',1000),
                ('父后缀，s','parent_suffix_ms',1000),('child 1 后缀，s','child1_suffix_ms',1000),
                ('child 2 后缀，s','child2_suffix_ms',1000),('child 3 后缀，s','child3_suffix_ms',1000),
                ('启动到全部后缀完成，s','total_ms',1000),('四 VM PFN，MiB','memory_mib',1),
                ('执行峰值，MiB','peak_mib',1),('执行内存积分，GiB·s','cgroup_gib_seconds',1),
                ('执行 CPU，core-s','cpu_ms',1000),('RAM/device 快照大小，MiB','snapshot_mib',1),
                ('新增数据/索引层分配，MiB','layer_allocated_mib',1)]]),
        '', 'child 首动作沿用原采样命令，不是统一的大文件扫描。父和三个 child 的工作量不同，因此各分支时长不能互相当作性能对照；对应角色的 IDAX/O 才是一对。',
        '', '分支任务在四台 VM 的后缀全部完成时结束。PFN 观察在执行后进行；执行峰值、CPU 和 GiB·s 截止于任务完成，不包含观察与清理。',
        '', '保留两轮完整保存/恢复结果，单位 ms。第二轮 IDAX 的等待集中在来源预建（prefault），三个 child 分别约 907–950 ms；第一轮约 87–98 ms。现有分段记录能定位等待阶段，不能进一步区分底层 I/O 与并发缺页原因；没有删除这一轮或追加实验平滑它。',
        '', '后续定向优化见 [热范围预建恢复阶段](../improvement/20261130-restore-prefault-latency/README.md)：比较当前 C1 与候选，验证恢复收益及首工具、后缀和资源开销，不重跑完整矩阵。',
        '', table(['轮次','保存 IDAX/O','并行恢复 IDAX/O','完整 ready IDAX/O','最慢 child prefault IDAX/O'],[
            [str(n+1),*[f"{value(branch,k)['idax_samples'][n]:.3f} / {value(branch,k)['overlaybd_samples'][n]:.3f}"
                for k in ('save_ms','restore_ms','ready_ms','child_prefault_ms')]] for n in range(2)]),
        '', '## 5. 内存分解',
        '', table(['PFN 分区，MiB：IDAX / O',*[label for label,_ in tasks],'Xarray 四分支'],[
            [label,*[pair(g,key) for _,g in tasks],pair(branch,key)]
            for label,key in [('来源正文','source_body_mib'),('来源索引','source_index_mib'),
                ('RAM/磁盘快照驻留','snapshots_mib'),('其他 backing','other_backing_mib'),
                ('QEMU/后端等剩余页','other_workers_mib'),('控制器/辅助剩余页','controller_auxiliary_mib'),
                ('物理并集总量','memory_mib')]]),
        '', 'OverlayBD 的文件缓存主要位于 QEMU RAM，计入“QEMU/后端等剩余页”；IDAX 的共享正文在“来源正文”中。来源正文这一行不能单独作为两侧内存总量比较。分区按单样本去重并闭合；多轮中位数之间可能有舍入或非可加差异。PFN 检查验证相同来源偏移的共同页一致，产物核对验证各分支仍得到对应的真实修改。',
        '', '## 6. 已有最新 C1 的应用工具组',
        '', '该组采用训练后的 Xarray 布局，前缀为冷/热 import、grep 和 groupby pytest，随后父 + 三 child 执行固定后缀。它与上面的完整原始轨迹分别统计。完整 C1/O 配对数为 **8**，不是旧 C0/C1 的 9 对。',
        '', table(['指标','IDAX','OverlayBD','配对变化'],[
            [label,f"{value('trajectory-a',key)['idax_median']/scale:.3f}",f"{value('trajectory-a',key)['overlaybd_median']/scale:.3f}",change('trajectory-a',key)]
            for label,key,scale in [
                ('启动，s','startup_ms',1000),('冷 import，s','tool1_ms',1000),('热 import，s','tool2_ms',1000),
                ('grep，ms','tool3_ms',1),('groupby pytest，s','tool4_ms',1000),('工具累计，s','tools_ms',1000),
                ('3 次普通 checkpoint 累计，ms','ordinary_ms',1),('完整保存，ms','save_ms',1),
                ('三个 child 并行恢复，ms','restore_ms',1),('完整 ready，ms','ready_ms',1),
                ('最慢 child 首次 import，ms','child_first_slowest_ms',1),('全体后缀，s','suffix_ms',1000),
                ('轨迹墙钟，s','trajectory_ms',1000),('四 VM PFN，MiB','memory_mib',1),
                ('cgroup 峰值，MiB','peak_mib',1),('内存积分，GiB·s','cgroup_gib_seconds',1),
                ('RAM/device 快照，MiB','snapshot_mib',1)]]),
        '', '完整 ready 的绝对中位数接近，但配对比值显示 IDAX 的准备仍有成本；不能由两个绝对中位数直接推断逐轮优势。该组四 VM 的内存收益比单实例明显，整任务的时间收益则远小于冷读微基准的倍数。',
        '', '## 7. 读写机制补充：已有数据重算',
        '', '以下都是已有 C1 测量，每方 9 个完整配对样本，不代表真实 Agent 轨迹的平均操作分布。包含首批生成输入和固定输入追加；配对限定在同一批次/轮次，再汇总，来源和全部范围在 CSV/JSON 中保留。',
        '', table(['读访问，ms','IDAX','OverlayBD','配对变化'],[
            [label,f"{value('startup-read',key)['idax_median']:.3f}",f"{value('startup-read',key)['overlaybd_median']:.3f}",change('startup-read',key)]
            for label,key in [('256 MiB 冷 mmap，含 open','mmap_cold_ms'),('同一 mmap 热扫描','mmap_hot_ms'),
                ('正文热、重建 guest 映射','remap_ms'),('32 MiB 冷 read','read_cold_ms'),
                ('1024 个稀疏页冷读（有效 4 MiB）','sparse_cold_ms'),('同一稀疏集合热读','sparse_hot_ms')]]),
        '', '冷 mmap 扣除专门的冷态核验时间；mmap 每 4 KiB 页读一个字节，read 读取全部正文。三个冷输入使用独立 inode/物理范围。当前统一读组没有热 read，旧 M 版的热 read 数值不混入 C1。',
        '', '写入表为写 + 同步总时间，单位 ms，单元格为 IDAX / O。普通页为 16 KiB，共享页为 4 MiB；“周期”每 256 KiB 同步，普通 16 KiB 只发生一次。两侧在每一行使用相同大小及同步次数。',
        '', table(['页状态/大小','接口','同步','首次','重复','checkpoint 后'],[
            [('普通 16 KiB' if kind=='ordinary' else '共享 4 MiB'),mode,'最终一次' if sync=='batch' else '周期',
             *[pair('write-regression',f'{kind}-{mode}-{sync}-{state}-elapsed_ms') for state in ('first','repeat','postcut')]]
            for kind in ('ordinary','shared') for mode in ('pwrite','mmap') for sync in ('batch','periodic')]),
        '', '4 MiB 共享页的同步分量如下（包括 mmap 的相应同步工作），单位 ms：',
        '', table(['接口','同步','首次同步 IDAX/O','重复同步 IDAX/O','切点后同步 IDAX/O'],[
            [mode,'最终一次' if sync=='batch' else '周期',
             *[pair('write-regression',f'shared-{mode}-{sync}-{state}-sync_ms') for state in ('first','repeat','postcut')]]
            for mode in ('pwrite','mmap') for sync in ('batch','periodic')]),
        '', '全部 write/sync/elapsed 分量、切点后读回、范围和配对值保存在 [metrics.csv](data/20261130-agent-comparison/summary/metrics.csv)。读取较快不能推广为所有写入与 fsync 都较快。',
        '', '现有连续合成写集只作为补充边界，不参与三项真实任务的总体判断：',
        '', table(['指标：IDAX / O','4 MiB 写集，9 对','256 MiB 写集，5 对'],[
            [label,pair('trajectory-b',key,scale),pair('trajectory-large',key,scale)]
            for label,key,scale in [('普通 checkpoint 累计，ms','ordinary_ms',1),('完整保存，ms','save_ms',1),
                ('并行恢复，ms','restore_ms',1),('完整 ready，ms','ready_ms',1),('全部后缀，ms','suffix_ms',1),
                ('轨迹墙钟，s','trajectory_ms',1000),('PFN，MiB','memory_mib',1),('峰值，MiB','peak_mib',1),
                ('CPU，core-s','cpu_ms',1000)]]),
        '', '## 8. 正确性、局限与数据入口',
        '', '新实验共 16 个有效样本、680 次真实命令执行；14 组对应任务/分支最终产物逐字节比较全部一致。所有样本检查冷态、Direct I/O、退出后登记清零、清单 FD 关闭、cgroup 与私有运行目录释放。674 个动作的退出码与原采样完全一致，6 个差异均来自 `grep | head -80`：Sphinx 两个 OverlayBD 样本返回 0，原轨迹和 IDAX 返回 141（SIGPIPE），stdout/stderr 完全相同；Xarray early 的 child1 同一动作在四个样本中均返回 0，原记录为 141，两侧一致。保留全部差异，见 summary 的 action_audits。',
        '', '已有 C1 功能与 32 代生命周期验证继续有效，但旧 C1/C0 的无退化验收未全部通过，见 [优化阶段结果](../improvement/20261129-checkpoint-latency/RESULTS.md)。这次任务的重点是补齐真实场景对比，没有重复进行大规模微基准、故障边界或长期层数试验。',
        '', '结论的适用范围是本机、这些固定镜像/命令、一个父及三个 child。尚未量出生产分支分布下的平均收益、真实 LLM 推理重叠、压力下最大承载量和跨宿主恢复；也没有通过“仅基础层共享”消融单独归因 checkpoint 新增内容的收益。两轮实测与 100 ms 内存采样不能给出可靠 p95/p99。',
        '', '- [完整配对指标与范围](data/20261130-agent-comparison/summary/metrics.csv)',
        '- [逐真实工具动作](data/20261130-agent-comparison/summary/tools.csv)',
        '- [原始值、配对路径、未配对样本及产物核对](data/20261130-agent-comparison/summary/summary.json)',
        '- [新实验数据及离线准备成本](data/20261130-agent-comparison/README.md)',
        '- [复现方法](TESTING.md)',
        '- [此前 M/S 版本报告](RESULTS.md)：版本不同，保留作历史背景。', '']
    Path(destination).write_text('\n'.join(lines))


def plot(report, directory):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import numpy as np
    groups=report['groups']
    cases=[('Prettier / single','prettier-6604-single'),('Sphinx / single','sphinx-7590-single'),
           ('Xarray / single','xarray-6992-single'),('Xarray / 4 real branches','xarray-6992-early')]
    fig,axes=plt.subplots(1,4,figsize=(13,3.5),sharey=True,layout='constrained')
    for ax,(key,title) in zip(axes,[('total_ms','Execution wall time'),('memory_mib','Final PFN union'),
                                  ('peak_mib','Execution cgroup peak'),('cgroup_gib_seconds','Cgroup GiB-seconds')]):
        for n,(label,group) in enumerate(cases):
            m=groups[group]['metrics'][key]
            ax.barh(n,m['paired_ratio'],height=.48,color='#2878a5',alpha=.8)
            ratios=[a/b for a,b in zip(m['idax_samples'],m['overlaybd_samples'])]
            ax.scatter(ratios,[n-.08,n+.08],s=22,color='#e07b39',zorder=3)
        ax.axvline(1,color='#555',linewidth=1,linestyle='--')
        ax.set_title(title,fontsize=11);ax.set_xlabel('IDAX / OverlayBD')
        ax.set_xlim(0,max(1.3,max(a/b for _,g in cases for a,b in zip(
            groups[g]['metrics'][key]['idax_samples'],groups[g]['metrics'][key]['overlaybd_samples']))*1.08))
        ax.set_yticks(np.arange(len(cases)),[label for label,_ in cases])
        ax.spines[['top','right']].set_visible(False)
    axes[0].invert_yaxis()
    fig.suptitle('Original agent commands; 2 pairs; task execution metrics; lower is better',fontsize=11)
    directory=Path(directory)
    for suffix in ('svg','png'):
        fig.savefig(directory/f'comparison.{suffix}',dpi=160)
    plt.close(fig)
