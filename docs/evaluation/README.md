# 论文评测证据

[实采轨迹与冻结图](trajectories.md) · [主实验登记](../../evaluation/test1-e2e/README.md) · [当前安装](../implementation/03-build-and-environment.md#当前-idax-评测构建) · [离线复算](../implementation/04-testing-and-verification.md#当前评测的核验入口)

## C4 四路 BPO

**当前默认 I 的峰值为 8.056 GiB，整图 174.36 秒。相对同图的历史 S，峰值低 19.43%，相对历史 D 低 11.23%。** S 是保留缓存的 TrEnv-X 同栈代理，D 在 S 上增加保存时清缓存。[当前结果表](../../evaluation/test1-e2e/ACCEPTANCE.md#当前默认-idax-的-c4-bpo-结果)列出了两组差值、并发均值、内存时间积、RAM 导出及对应时延。原生 TrEnv-X 尚未独立对测。

### 哪些结果可以直接比较

| 要回答的问题 | 使用哪份回执 | 证据边界 |
| --- | --- | --- |
| 当前默认版完成同样工作要多少资源 | [新批 `kVXvC4gp`](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/cost.csv) 的 `trial/I`，构建 `946901b4` | [工程复测](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/ACCEPTANCE.md)只测 I。同图同镜像配方，更新 guest 内核并重新制备后备。与历史 D 比，整图少 4.42 秒，保存多 0.85 秒 |
| 哪一批对照锁定了相同内核与 VMM | [原批 `40N9xYUg` 的 S、D、I](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/cost.csv)，构建 `0ff3a448` | [旧版同批差值](../../evaluation/test1-e2e/c4/batches/40N9xYUg/rollout/effects.csv)只能用于解释旧版。其 I 峰值为 8.659 GiB，新成本表的 `r1/I` 也指这次执行 |
| 目前能否归因于按版本共享 | [后继并发区间](../../evaluation/workloads/common/replay/cost.py)与[末波](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/terminal.csv)结合单独的文件页诊断 | 全组内存还包含 RAM 镜像、匿名页、其他文件后备和服务。新版本在这张图上尚无同条件逐页归因 |

复算时先核对 `graph`、`digest`、`round`、`variant`、`build`、`backing` 和 `result_sha256`。对同一指标分别计算 `(I / S − 1) × 100%` 和 `(I / D − 1) × 100%`，取整前计算。`peak_gib` 是整组 cgroup 的 `memory.peak`。`concurrent_avg_gib` 只对至少两台后继已恢复且尚未开始退出的时段积分后除以时长。`gib_s` 覆盖整图。`ram_mib` 是两次新增 RAM 层的累计大小。

每台 VM 1 vCPU、4 GiB，整组 12 GiB 无交换，末波四路，去除模型等待。默认 I 的 27/27 份反馈精确匹配。原批三图已冻结，PaTR 首差后停查，正式计时仅 BPO 三组通过。详见[轨迹长度与执行状态](trajectories.md#c4-的三个计数口径)。

### 哪些数据能说明共享

1. [旧版 C4 独立页诊断](../../evaluation/test1-e2e/c4/batches/ITKvs5XD/ANALYSIS.md)中，旧 I 与 D 在三路复制源上都形成了约 600.55 MiB 的额外普通缓存。两组峰值有差，仍不能据此证明这些文件页已经去重。
2. [默认版双 VM 测试](../../improvements/dax-readahead/results/batched-pages.csv)中，23,055 个有封存来源的整页均指向相同宿主页框，读取时新增普通源页为零。单独一个空洞没有来源帧。复制目标合计 1,536 页，实际写者新增四页。这是专用样例，不能替代新版 C4 的逐页测量。
3. [末波时间序列](../../evaluation/test1-e2e/c4/batches/kVXvC4gp/rollout/terminal.csv)中，相对仅在保存时报告小块的版本，默认版在首路至末路完成期间总内存均值少 665 MiB，其中匿名少 611 MiB。该结果支持优先检查客体空闲页的宿主驻留。报告数含重复和继承，不能直接折算节省量。
4. [历史 Maven BPO 的独立页诊断](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/PAGE_CACHE.md#1-先固定同一批真实读者)给出了有实际文件读者的例子。按 D 对 I 冗余差最大的三组共同观测点选取，11,419 个候选页中对齐了 5,137 页。相同版本与偏移、相同读者集合下，S、D、I 各占 43.25、82.21、20.07 MiB。I 比 S 少 23.18 MiB 实际副本，其中 [21.89 MiB 来自跨父快照的副本](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/PAGE_CACHE.md#2-bpo-揭示了两种共享机会)。该数只适用于这组页和这个时点，不能外推到整张图或新版 C4。

## 从受控场景到开放式任务

早期受控基准适合在已知工作集上查机制。预设产物、操作与分叉也会影响哪些文件留在父 RAM 中，哪些由多个后继重读，以及可合并的步骤有多少。[当前方法](../../evaluation/test1-e2e/README.md#为什么换成开放式采样)让模型在上游 VM 自主选择命令，用真实反馈修订，再由 Codex 依据完整轨迹和逐步读写选择分叉。三组无模型执行同一张冻结图，锁定命令、父链和验收条件，避免各自求解造成工作量差异。

[选题](../../evaluation/test1-e2e/README.md#寻找什么样的工作负载)关注分叉后还有多少工作、真实后继是否读取同版增量、改写后还有哪些旧页继续被需要。只有全程可复现、同图同内核的系统对照才能检验当前实现相对 S 的增益。D 用来检验简单清缓存能解释多少现象。若只观察到 RAM 导出缩小，要单独报告，不推断并发页副本已减少。

## 其他负载与历史证据

[Maven 的三策略实测](../../evaluation/test1-e2e/maven/batches/tdBcsxQa/ANALYSIS.md)分别核对 RAM 镜像、整组峰值与分叉后同版文件页的副本。[单路长度](trajectories.md#长序列已有覆盖与缺口)明显超过 C4，使用旧版协议和构建。评估新版本的长序列表现仍需同条件验证。

[GPT 两系统复测](../../improvements/rollouts/controlled/gpt/PERFORMANCE.md)的 48 对峰值内存几何平均下降 14.66%。[测试方式与任务限制](../../improvements/rollouts/controlled/gpt/README.md)说明哪些读写行为由研究者指定。

[论文主线](../design/08-paper-narrative.md#evaluation)研究跨代文件共享能节省多少资源，以及工具和检查点时延是否受影响。[早期五系统方案](../../evaluation/docs/README.md#选择对照系统)统一定义五个系统、24 张图、每组干净起点与[五类指标](../../evaluation/docs/README.md#每组的五类指标)。**五系统主表尚未完成。** TrEnv-X 用同栈仅共享基底的 S 代理。早期上游 AgentENV 的结果、同栈 S/I 的局部复测和待接入的原生 Firecracker、E2B 不能拼接成一张主表。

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
