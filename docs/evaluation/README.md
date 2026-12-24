# 论文评测证据

[HPDC ’27 论文主线](../design/08-paper-narrative.md#evaluation)关注固定资源下并行分支的执行成本。复核时按[构建与开关](../../improvements/STATUS.md)、任务图、等待和内存预算区分批次。以下证据各有自己的对照与分母。

## 机制与整图成本

| 要核对的问题 | 数据和分母 | 结论边界 |
| --- | --- | --- |
| 回收后能否重建共享 | [受控页帧对照](../../improvements/standard-kvm/results/evidence/opt_pfns.csv#L50-L68)按两路读者共同访问的同源页计数。[真实后继](../../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期)另列尾页和无观测项 | 物理页帧可随回收变化。重读时需重新核对两路映射 |
| 写入是否隔离，保存后如何共享 | [恢复与隔离](../../improvements/agent-rollout/results/ACCEPTANCE.md#正确性与恢复)按分支核对旧根、父退出和反馈。[封层与交接](../../improvements/hpdc27/results/ACCEPTANCE.md#五图机制复核)按保存点核对 | 交接次数不能换算成物理共享页数。按需映射与主动交接的单项代价见[历史同栈配对](../../improvements/standard-kvm/results/evidence/opt_comparisons.csv) |
| 压实能否保住共享 | [历史 F2 和 F3](../design/07-evaluation-results.md#L141-L160)分别测小文件残留和新旧分支共存时的驻留页。[版本回收](../../improvements/standard-kvm/results/EVIDENCE.md#版本回收)另测块释放和搬迁 | 五图的 23 次保存均未触发压实，无法用来估算收益 |
| 执行相同任务的成本 | [五张冻结图](../../evaluation/workloads/README.md#五张冻结图)按[整图](../../improvements/agent-rollout/results/tables/graphs.csv)逐一配对。按[计时边界](../../improvements/agent-rollout/results/tables/boundaries.csv)另算每臂每题一次制备 | 每图每臂一次、零模型等待。两组构建与策略有多项差异 |
| 内存用量和压力 | [内存表](../../improvements/agent-rollout/results/tables/memory.csv)对整组 `memory.current` 积分，峰值取 `memory.peak`。[资源表](../../improvements/agent-rollout/results/tables/resources.csv)另列扫描、重读和 OOM | cgroup 记账无法确定哪些页物理共享 |
| 并行执行和保存各占多久 | [恢复](../../improvements/agent-rollout/results/tables/restores.csv)按分支配对，[保存](../../improvements/agent-rollout/results/tables/saves.csv)按检查点统计。整图墙钟按[波次](../../improvements/agent-rollout/results/tables/waves.csv)切分 | 同波的多路恢复和工具执行有重叠，不能把分支用时相加 |

## 并行扩展性

| 证据 | 实测范围 | 能回答的问题 |
| --- | --- | --- |
| [历史 E2](../design/07-evaluation-results.md#L50-L63) · [原表](../../IDAX_sandbox/results/paper-eval/paper_eval_summary.csv#L20-L31) | 嵌套宿主上，1、4、7 台 VM 并行执行相同的 Xarray 主干命令 | 并发增加时物理内存如何增长？7 路时 IDAX 的物理页并集比同栈 OverlayBD 小 29.1%，24 GiB 宿主未饱和 |
| [标准 KVM 五图](../../improvements/agent-rollout/results/tables/graphs.csv) · [逐波耗时](../../improvements/agent-rollout/results/tables/waves.csv) | 每图按原定分支和预算回放，最多同时存活 8 台 VM | 给定并发下整波多久完成？Ruff BPO 第六波八路并行，期间没有保存，耗时从 133.23 秒降至 96.51 秒 |

**单机容量和持续吞吐仍待验证。** 上述两批的构建、对照和负载不同，不能拼成一条扩展曲线。判断同机能多跑多少分支，需要在相同 CPU、内存预算、恢复承诺和反馈时限下，观察并发增加时的尾延迟、每秒按时完成且反馈等价的分支数，以及满足时限的最大并发数。峰值和内存时间积分都不能直接换算成容量。

[统一命令](../../evaluation/README.md) · [五图复算](../../improvements/agent-rollout/results/REPRODUCE.md) · [单轮验收](../../improvements/agent-rollout/results/ACCEPTANCE.md)

## 历史回归输入

下列输入用于旧接口、物理页共享和恢复正确性验证。任务目录保留对应的提交、镜像和终验条件。

| 回归场景 | 固定输入 |
| --- | --- |
| 单应用执行 | [Prettier #14400](../../moti/experiments/exp1-single-app-smoke/workloads/prettier-14400/) |
| 多轮代码修改 | [Prettier #6604](../../moti/experiments/exp2-multi-rounds/workloads/prettier-6604/) |
| 多代 fork 与释放 | [Prettier](../../moti/experiments/exp3-RL-fork/workloads/prettier-6604-rl-fork/task.json) · [Sphinx](../../moti/experiments/exp3-RL-fork/workloads/sphinx-7590-rl-fork/task.json) · [Xarray](../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/task.json) |

[独立文件系统测试](../../idaxfs/performance/WORKLOADS.md)仍使用这些输入。Xarray 的原始轨迹也是当前 BPO 图的来源，历史回归结果与当前五图成本分开报告。
