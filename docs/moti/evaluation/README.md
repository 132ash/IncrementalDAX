# FAST'28 Evaluation 计划

评估日期：2026-11-30。本文是论文实验设计与实施计划；除明确标注的已有测量外，所有实验、目标规模和图表均待执行。本次没有启动 VM、运行工作负载或重新测量性能。

**建议将论文的核心结论定为：在相同文件与执行状态语义下，Incremental DAX 使基础镜像及运行中封存的文件页跨 VM 共享，降低有状态分支执行的部署内存成本，并量出为此付出的 checkpoint、访问和管理成本。** 训练吞吐提升应由实际 controller / RL 集成实验支持；不能从单次冷读或文件缓存下降直接推导。

## 1. 最重要的选择

| 问题 | 建议 | 原因 |
| --- | --- | --- |
| 主 baseline | OverlayBD、同 native 后端的 block-only、Base-DAX、完整 IDAX 四列 | 分别回答现有块路径、后端优化、基础共享、增量共享的贡献；当前两套后端二进制不同，不能仅凭都叫 OverlayBD 就认为只差 DAX |
| 外部系统 | 优先复现 DeltaBox；以原始基础 DAX 版 TrEnv-X 做部署交叉检查；审计 virtiofs DAX 的可运行性 | 回应快速 checkpoint 和现成共享文件系统两个替代方案；按隔离、恢复与持久化语义分别报告 |
| 第一阶段应用 | Prettier、Xarray、Sphinx、C4、CompCert、PDF.js、Cython、文本编辑，共 8 个种子任务 | 保留已有回归，增加安装、构建、数据变换和小工作集；不只挑驻留量最大的任务 |
| 最关键的新实验 | 相同前缀和分支事件下，Base-DAX 与 IDAX 的逐层物理内存、GiB·s 和完整墙钟 | 直接证明 checkpoint 新增内容的贡献，避免主要收益来自已有基础镜像共享 |
| rollout 场景 | 无中途分支、共同前缀分支、终态 judge；树搜索另设子集 | 这些事件的状态寿命和共读条件不同。线性工具轨迹不能充当生产 fork 分布 |
| 首要工程前置 | 固定最新实现；增加两个消融模式；建立无全树扫描的计量；补齐外部 replay payload 和镜像 | 先获得可解释、可复现的比较，再扩大矩阵 |

详细方案：

- [Baseline 选择与公平性](BASELINES.md)：哪些系统必须测，哪些只能在共同语义子集比较。
- [应用与 trajectory 审计](WORKLOADS.md)：全部外部任务的取舍、具体切点、数据可用性和分支生成方法。
- [实验矩阵与图表](EXPERIMENTS.md)：每个研究问题的变量、指标、实现入口与执行顺序。
- [测量与复现协议](METHODOLOGY.md)：物理内存、时间边界、统计、正确性及资源配置。
- [相关论文及证据索引](REFERENCES.md)：DeltaBox、TVCache、AgileLog、RASK 的方法借鉴与版本核对。

## 2. 对当前项目的理解

当前系统复用 ext4 的文件语义、Linux 普通 folio 的私有写入和写回，以及 OverlayBD 的持久层。IDAX 维护文件偏移到不可变来源的关联，通过 guest 设备与 KVM 将多个 VM 映射到同一宿主文件页。这里的 DAX 使用普通存储与宿主 DRAM 缓存，不要求物理持久内存。[架构](../../incremental-dax/docs/ARCHITECTURE.md)

普通 checkpoint 原位封层并更新来源，父 VM 保留热普通 folio；实际 fanout 才交接合格驻留页并保存 RAM/device 状态。基础清单离线生成，运行时保留小增量；设备描述按活跃范围登记。当前共享资格还受完整页、文件大小、训练范围和来源布局影响。[文件访问](../../incremental-dax/docs/FILE-ACCESS.md)、[来源清单](../../incremental-dax/docs/SOURCE-CATALOG.md)、[Checkpoint](../../incremental-dax/docs/NATIVE-CHECKPOINT.md)

因此需分别证明四件事：版本身份和写隔离正确；后续封存页确实被多个分支读取和共享；共享收益超过来源正文超取及元数据开销；内存节省能够降低整个任务的资源占用或提高固定预算内的有效吞吐。不能将任意字节相同的独立输出视为可合并页。

## 3. 已有证据与缺口

| 证据 | 可以支持 | 尚不能支持 |
| --- | --- | --- |
| motivation 三个修复任务、七条路径、三种调度 | 文件共享机会与固定动作回放方法 | 生产 RL 分支分布、一般进程状态恢复、完整 checkpoint 提速。每组仅一次成对运行，部分 raw 未在 checkout 中 |
| 内存优化版四实例 Xarray：2910.789 / 4227.051 MiB，配对节省 31.3%，每方 6 轮 | 这一版本和形状下的净物理内存收益 | 最新版本结果、增量层独立贡献、最大承载量 |
| S1 单实例：工具累计 15.546 / 16.312 s；稳态 999.980 / 969.984 MiB，3 轮 | 冷读收益与单实例额外内存同时存在 | 所有应用都更快或更省内存 |
| S1 普通 checkpoint：120.416 / 78.907 ms，3 轮 | 旧起点的额外成本 | 当前 C1 的 checkpoint 时延 |
| 11 月 30 日 checkpoint 优化阶段 | P1–P4 已有功能、故障和分段数据；P5 首批 75 个有效样本，保存/ready 达阶段目标 | 工具、冷读和周期 fsync 的置信上界仍待确认；最终验收前不宣布当前候选全部通过 |
| 外部 10 任务、652 工具、662 驻留边界 | 扩展应用类型、定位候选前缀与后缀 | 多 VM 共享、无观察器扰动的内存需求、端到端 RL 提速 |

本表的斜线为 IDAX/OverlayBD，来源分别是 [motivation 结果索引](../../motivation/results/README.md)、[性能总结](../../incremental-dax/performance/RESULTS.md)、[checkpoint 阶段记录](../../incremental-dax/improvement/20261129-checkpoint-latency/STEP.md)和[外部数据固定版本](https://github.com/RyanShen30/AgentSandboxWorkloadResults/tree/cbe767b2aa23ceb59875b1cb0a7a6141c749312a)。不同批次、版本和时间边界不能拼接成一组结果。

本次读取时，本地 HEAD 为 `2f3755cf7552b026d019e78f9f9b1e66ff0e8668`，工作区存在大量未提交实现和文档更新，**该 HEAD 不能唯一代表当前实现**。论文版本需要另存完整源码、构建与输入清单。最新阶段以其 [README](../../incremental-dax/improvement/20261129-checkpoint-latency/README.md) 和实际验收产物为准；上层历史索引的状态可能滞后。

## 4. 建议的论文章节

下面的编号是稿件组织建议，不预设 FAST'28 尚未核对的篇幅规则。建议正文约 5–6 页 evaluation、2 张设置表和 8–9 张组合图，完整矩阵与逐样本数据放 artifact。

| 小节 | 要回答的问题 | 主要证据 |
| --- | --- | --- |
| §7.1 Experimental Setup | 比较是否具有相同状态、隔离和资源约束？ | 硬件/软件表；baseline 语义表；任务与 trace 表 |
| §7.2 End-to-End Sandbox Efficiency | 在相同逻辑任务下，实际省多少内存、时间，能多承载多少工作？ | 完整墙钟、峰值、GiB·s、完成率；固定预算吞吐 |
| §7.3 Benefits of Incremental Sharing | 后续 checkpoint 内容相对基础共享贡献多少？ | Base-DAX 对照；base/history/private 分解；共读与复用次数 |
| §7.4 Lifecycle and File Access Costs | 保存、恢复、首工具、COW、同步的代价是什么？ | 逐事件分解；读写微基准；单实例和低重叠反例 |
| §7.5 Scalability and Resource Pressure | 分支变多、历史变深、内存变紧后是否仍有效？ | fanout、保留快照寿命、回收重读、长期资源、相邻任务干扰 |
| §7.6 Design Contributions and Correctness | 哪些设计带来净收益，哪些语义和故障已验证？ | 消融、未训练任务、失效/恢复矩阵；局限性 |

主文首先报告应用结果，再解释机制。将 IDAX 相对 OverlayBD 和相对 Base-DAX 的收益并列显示；如果增量收益只在若干安装/构建后缀上出现，就按条件给出结论，不用跨任务平均值掩盖。

## 5. 投稿前的最低证据集合

1. **完整的同栈四方对照。** 每个种子任务完成无中途分支和一个预先定义的相关场景；Xarray 属于调优任务，单列。两个消融必须有内容及失效检查。
2. **至少两个不同应用家族的真实历史页复用证据。** 例如安装后的依赖和构建后的工具链；由实际 suffix 的读取与宿主 PFN 证明。若只发现基础页复用，则收窄论文贡献。
3. **一个强外部系统和一个现成文件共享方案的可行性评估。** 优先 DeltaBox AE 与 virtiofs DAX；可比较的完成复现，不能比较的记录具体版本、失败点、语义差异及替代证据。
4. **部署资源闭环。** 包含 VM、后端、controller、共享来源、保留快照和内核成本；给出 GiB·s 与固定预算有效吞吐，保留现有 baseline 的合法 RAM CoW 和回收能力。
5. **泛化与失败边界。** 未训练任务、低共读、单实例、写密集和内存压力；不能仅用为 Xarray 学到的布局证明普遍性。
6. **正确性与长期运行。** 文件/进程状态契约、并发写隔离、fsync、已确认切点恢复、失败清理，以及至少 256 代的层/FD/索引增长。
7. **至少一个实际 controller 集成。** 固定事件回放是主体，在线执行用于验证接口和资源竞争。若声称 RL training speedup，还须测量真实 training step、reward 和预算匹配；仅有 delay 注入时改称受控场景。

执行优先级是：先冻结和计量，再实现 Base-DAX / Native-block，随后做 PDF.js、C4、CompCert 的历史页复用试验，接着扩展完整任务与容量。完整计划见[实验矩阵](EXPERIMENTS.md)。
