# 论文评测证据

[实采轨迹与冻结图](trajectories.md) · [主实验登记](../../evaluation/test1-e2e/README.md) · [当前安装](../implementation/03-build-and-environment.md#当前-idax-评测构建) · [离线复算](../implementation/04-testing-and-verification.md#当前评测的核验入口)

## C4 四路 BPO

**同版对照表明，在此图上，IDAX 比保留缓存的 TrEnv-X 同栈代理 S 使用更少的内存。** [原三组](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/cost.csv)使用相同的 `standard-kvm-clear` 内核和 VMM。S 共享基底并保留父 RAM 缓存，D 在同一代理上增加保存时清缓存，I 允许按块版本共享增量来源并主动交接。S、D 均为同栈代理。没有直接运行原生 TrEnv-X。

| 组别 | 构建摘要 | 峰值 GiB | 并发均值 GiB | 内存时间积 GiB·s | 墙钟 s | 两次保存合计 s | 新增 RAM MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 原 S，保留缓存 | `0ff3a448` | 9.999 | 8.502 | 935.39 | 183.88 | 2.17 | 1614.71 |
| 原 D，保存时清缓存 | `0ff3a448` | 9.076 | 7.622 | 799.48 | 178.78 | 1.97 | 901.12 |
| 原 I | `0ff3a448` | 8.659 | 7.338 | 781.63 | 179.32 | 2.58 | 925.39 |
| [新默认 I，独立批](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/cost.csv) | `946901b4` | **8.056** | **6.185** | **661.98** | **174.36** | 2.82 | **615.08** |

- [同版比较](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/effects.csv)中，原 I 相对 S 峰值低 13.40%，墙钟短 2.48%。相对 D 峰值低 4.60%，墙钟长 0.30%。
- [独立工程比较](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/ACCEPTANCE.md)沿用同图、同镜像配方与资源限制，替换 guest 内核，重新制备后备。新默认 I 与原 S 的数值差为峰值低 19.43%、墙钟短 5.18%。相对原 D 峰值低 11.23%、墙钟短 2.47%，两次保存仍多用 0.85 秒。这里复用了旧对照，不能分离批次波动或推断稳定加速。

**证据范围。** 每台 VM 1 vCPU、4 GiB，整组 12 GiB 无交换，末波四路。按原命令回放，模型等待归零，27/27 反馈精确匹配。峰值取整组 cgroup 的 `memory.peak`，并发均值按并发区间积分，RAM 导出只累计两个新增层。原批三图已冻结，PaTR 首差后停查，正式计时仅 BPO 三组通过。详见[轨迹长度与执行状态](trajectories.md#c4-的三个计数口径)。

### 哪些数据能说明共享

1. [旧版 C4 独立页诊断](../../evaluation/test1-e2e/c4/batches/ITKvs5XD/ANALYSIS.md)中，旧 I 与 D 在三路复制源上都形成了约 600.55 MiB 的额外普通缓存。两组峰值有差，仍不能据此证明这些文件页已经去重。
2. [默认版双 VM 测试](../../improvements/dax-readahead/results/batched-pages.csv)中，23,055 个有封存来源的整页均指向相同宿主页框，读取时新增普通源页为零。单独一个空洞没有来源帧。复制目标合计 1,536 页，实际写者新增四页。这是专用样例，不能替代新版 C4 的逐页测量。
3. [末波时间序列](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/terminal.csv)中，相对仅在保存时报告小块的版本，默认版在首路至末路完成期间总内存均值少 665 MiB，其中匿名少 611 MiB。该结果支持优先检查客体空闲页的宿主驻留。报告数含重复和继承，不能直接折算节省量。

## 其他负载与历史证据

[Maven 的三策略实测](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md)分别核对 RAM 镜像、整组峰值与分叉后同版文件页的副本。[单路长度](trajectories.md#长序列已有覆盖与缺口)明显超过 C4，使用旧版协议和构建。评估新版本的长序列表现仍需同条件验证。

[GPT 两系统复测](../../improvements/rollouts/controlled/gpt/PERFORMANCE.md)的 48 对峰值内存几何平均下降 14.66%。[测试方式与任务限制](../../improvements/rollouts/controlled/gpt/README.md)说明哪些读写行为由研究者指定。

[论文主线](../design/08-paper-narrative.md#evaluation)研究跨代文件共享能节省多少资源，以及工具和检查点时延是否受影响。[主实验方案](../../evaluation/docs/README.md#选择对照系统)统一定义五个系统、24 张图、每组干净起点与[五类指标](../../evaluation/docs/README.md#每组的五类指标)。**五系统主表尚未完成。** TrEnv-X 用同栈仅共享基底的 S 代理。早期上游 AgentENV 的结果、同栈 S/I 的局部复测和待接入的原生 Firecracker、E2B 不能拼接成一张主表。

## 八任务回放与慢样本

[早期固定拓扑八任务实验](../../improvements/rollouts/controlled/llm/results/ACCEPTANCE.md)用 `readahead` 比较完整 IDAX（I）与 S。[EPCC 采样](../../evaluation/docs/agent.md#轨迹的来源)时模型依据 VM 反馈选择工具参数，研究者限定工具、分叉和评分。计时重放[同一套图](../../evaluation/archive/workloads/README.md#epcc-八任务运行图)，模型等待归零。下表是[两轮配对几何平均变化](../../improvements/rollouts/controlled/llm/results/aggregate.csv)，负值表示 I 较小。各轮复用同一轨迹。

| 任务 | 配对 | 峰值内存 | 平均驻留 | 内存积分 | 工具均值 | 整图 | 工具均值回退超过 5% |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 六个数据任务 | 36 | −22.64% | −21.24% | −24.30% | +0.74% | −3.89% | 9/36 |
| Django、Xarray | 12 | −0.13% | −0.43% | −2.97% | −6.04% | −2.55% | 0/12 |
| 全部 | 48 | −17.54% | −16.49% | −19.46% | −1.00% | −3.56% | 9/48 |

六个数据任务按分叉前发布、分叉后重读的特点选取，36 对内存三项均下降。两个代码对照主要读取源码，写入很少。全部 48 对中有 1 对整图慢超过 5%。当时只在每轮开始检查宿主平稳度。[逐组补表](../../improvements/rollouts/runtime/latency/results/epcc.csv)按回执摘要与原表连接，复算同一批次的宿主 page cache 及完整 C/R。下表比较每图缓存时间均值与采样峰值、每次完整保存及每次恢复的平均耗时。

| 任务 | 缓存均值 | 缓存采样峰值 | 保存 | 恢复 |
| --- | ---: | ---: | ---: | ---: |
| 六个数据任务 | −23.26% | −25.20% | −23.29% | −0.14% |
| Django、Xarray | −0.57% | −0.06% | +0.52% | +0.04% |
| 全部 | −18.13% | −19.58% | −17.92% | −0.09% |

[读路径复核](../../improvements/rollouts/runtime/stream/results/ACCEPTANCE.md)只覆盖四张图。在同一批只读后备上，SQLite PATR 的交接页重读提示从每图约 63,416 次降至 983 次。工具均值相对 S 的变化从 +8.82% 变成 −1.76%，两个构建各两对。DistilBERT 仍出现长尾。不能用这些结果覆盖原批次中的慢样本。

[历史逐组复核](../../improvements/rollouts/runtime/latency/results/ACCEPTANCE.md#本次逐组复核结果)在 stream 上测了 DistilBERT BPO、C4 BPO、SQLite PATR，共六对。工具均值回退超过 5% 为 0/6，最差 +3.77%。峰值内存、宿主文件缓存均值、保存、恢复和整图的几何平均变化分别为 −19.20%、−20.15%、−17.99%、+4.07%、−4.99%。BPO 的额外耗时集中在并发恢复请求。扩大基础镜像预读使两边的绝对时间都上升，该批保留 stream。两轮不足以估计长尾发生率。

[受控六任务](../../improvements/rollouts/runtime/readiness/results/ACCEPTANCE.md)使用固定手工参数，见[与采样图的逐图比较](../../improvements/rollouts/controlled/llm/results/comparison.csv)。[缓存热度](../../improvements/standard-kvm/results/indexed-handoff/ACCEPTANCE.md#缓存热度与归还)、[写入索引与独立归还](../../improvements/standard-kvm/results/indexed-handoff/ACCEPTANCE.md)和[负载筛选](../../evaluation/docs/workloads.md#单轮选型)另有专用输入。复核各阶段须区分[构建和开关](../../improvements/STATUS.md)、图摘要、等待和资源预算。

## 机制与整图成本

下表索引历史机制实验与[标准 KVM 五图初测](../../improvements/agent-rollout/results/ACCEPTANCE.md)。初测只比较上游 AgentENV 和当时的 IDAX。按物理页帧号（PFN）去重回答实际共享了哪些页，按 cgroup 计费回答整组占了多少内存。两者分开报告。

| 要核对的问题 | 数据和分母 | 结论边界 |
| --- | --- | --- |
| 回收后能否重建共享 | [受控页帧对照](../../improvements/standard-kvm/results/evidence/opt_pfns.csv#L50-L68)按两路读者共同访问的同源页计数。[真实后继](../../improvements/standard-kvm/results/EVIDENCE.md#文件生命周期)另列尾页和无观测项 | 物理页帧可随回收变化。重读时需重新核对两路映射 |
| 写入是否隔离，保存后如何共享 | [恢复与隔离](../../improvements/agent-rollout/results/ACCEPTANCE.md#正确性与恢复)按分支核对旧根、父退出和反馈。[封层与交接](../../improvements/agent-rollout/results/ACCEPTANCE.md#五图机制复核)按保存点核对 | 交接次数不能换算成物理共享页数。按需映射与主动交接的单项代价见[历史同栈配对](../../improvements/standard-kvm/results/evidence/opt_comparisons.csv) |
| 压实能否保住共享 | [历史 F2 和 F3](../design/07-evaluation-results.md#L141-L160)分别测小文件残留和新旧分支共存时的驻留页。[版本回收](../../improvements/standard-kvm/results/EVIDENCE.md#版本回收)另测块释放和搬迁 | 五图的 23 次保存均未触发压实，无法用来估算收益 |
| 执行相同任务的成本 | [五张冻结图](../../evaluation/archive/workloads/README.md#五张冻结图)按[整图](../../improvements/agent-rollout/results/tables/graphs.csv)逐一配对。按[计时边界](../../improvements/agent-rollout/results/tables/boundaries.csv)另算每臂每题一次制备 | 每图每臂一次、零模型等待。两组构建与策略有多项差异 |
| 内存用量和压力 | [内存表](../../improvements/agent-rollout/results/tables/memory.csv)对整组 `memory.current` 积分，峰值取 `memory.peak`。[资源表](../../improvements/agent-rollout/results/tables/resources.csv)另列扫描、重读和 OOM | cgroup 记账无法确定哪些页物理共享 |
| 并行执行和保存各占多久 | [恢复](../../improvements/agent-rollout/results/tables/restores.csv)按分支配对，[保存](../../improvements/agent-rollout/results/tables/saves.csv)按检查点统计。整图墙钟按[波次](../../improvements/agent-rollout/results/tables/waves.csv)切分 | 同波的多路恢复和工具执行有重叠，不能把分支用时相加 |

## 并行扩展性

| 证据 | 实测范围 | 能回答的问题 |
| --- | --- | --- |
| [历史 E2](../design/07-evaluation-results.md#L50-L63) · [原表](../../IDAX_sandbox/results/paper_eval_summary.csv#L20-L31) | 嵌套宿主上，1、4、7 台 VM 并行执行相同的 Xarray 主干命令 | 并发增加时物理内存如何增长？7 路时 IDAX 的物理页并集比同栈 OverlayBD 小 29.1%，24 GiB 宿主未饱和 |
| [标准 KVM 五图](../../improvements/agent-rollout/results/tables/graphs.csv) · [逐波耗时](../../improvements/agent-rollout/results/tables/waves.csv) | 每图按原定分支和预算回放，最多同时存活 8 台 VM | 给定并发下整波多久完成？Ruff BPO 第六波八路并行，期间没有保存，耗时从 133.23 秒降至 96.51 秒 |

**单机容量和持续吞吐仍待验证。** 上述两批的构建、对照和负载不同，不能拼成一条扩展曲线。判断同机能多跑多少分支，需要在相同 CPU、内存预算、恢复承诺和反馈时限下，观察并发增加时的尾延迟、每秒按时完成且反馈等价的分支数，以及满足时限的最大并发数。峰值和内存时间积分都不能直接换算成容量。

[统一命令](../../evaluation/README.md) · [五图复算](../../improvements/agent-rollout/results/ACCEPTANCE.md#复算五图) · [单轮验收](../../improvements/agent-rollout/results/ACCEPTANCE.md)

## 历史回归输入

下列输入用于旧接口、物理页共享和恢复正确性验证。任务目录保留对应的提交、镜像和终验条件。

| 回归场景 | 固定输入 |
| --- | --- |
| 单应用执行 | [Prettier #14400](../../moti/experiments/exp1-single-app-smoke/workloads/prettier-14400/) |
| 多轮代码修改 | [Prettier #6604](../../moti/experiments/exp2-multi-rounds/workloads/prettier-6604/) |
| 多代 fork 与释放 | [Prettier](../../moti/experiments/exp3-RL-fork/workloads/prettier-6604-rl-fork/task.json) · [Sphinx](../../moti/experiments/exp3-RL-fork/workloads/sphinx-7590-rl-fork/task.json) · [Xarray](../../moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/task.json) |

[独立文件系统测试](../../idaxfs/performance/WORKLOADS.md)仍使用这些输入。Xarray 的原始轨迹也是初测 BPO 图的来源，历史回归结果与五图成本分开报告。
