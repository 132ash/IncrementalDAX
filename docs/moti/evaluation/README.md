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

当前系统复用 ext4 的文件语义、Linux 普通 folio 的私有写入和写回，以及 OverlayBD 的持久层。IDAX 维护文件偏移到不可变来源的关联，通过 guest 设备与 KVM 将多个 VM 映射到同一宿主文件页。这里的 DAX 使用普通存储与宿主 DRAM 缓存，不要求物理持久内存。[架构](../../idaxfs/ARCHITECTURE.md)

普通 checkpoint 原位封层并更新来源，父 VM 保留热普通 folio；实际 fanout 才交接合格驻留页并保存 RAM/device 状态。来源通过 ext4 布局和共享只读块索引按需解析，启动发布 0 条文件记录；紧凑窗口与短期 read 减少设备描述。当前配置的文件共享最小长度为 4 KiB，私有覆盖及文件尾部按普通文件语义处理。[文件访问](../../idaxfs/FILE-ACCESS.md)、[来源清单](../../idaxfs/SOURCE-CATALOG.md)、[Checkpoint](../../idaxfs/NATIVE-CHECKPOINT.md)

因此需分别证明四件事：版本身份和写隔离正确；后续封存页确实被多个分支读取和共享；共享收益超过来源正文超取及元数据开销；内存节省能够降低整个任务的资源占用或提高固定预算内的有效吞吐。不能将任意字节相同的独立输出视为可合并页。

## 3. 当前证据与扩展实验

| 已有证据 | 结果与下一步 |
| --- | --- |
| 三任务 × 三策略 × 4/7 轨迹：72 正常、36 详细 I/O 样本 | 总内存降低 11.0%–42.9%，12 个分支场景平均 restore 降低 13.5%–35.9%；继续扩展应用、分支形状与压力 |
| 完整快照保存与工具 CPU | IDAX / OverlayBD 完整保存为 0.90–1.09，工具 CPU 增加 2.0%–15.9%；同时观察 CPU 预算和端到端墙钟 |
| 仅基础层共享与增量共享消融 | 新增 32 MiB 的四 VM 实验验证了增量内容共享、首次交接成本与 child 首访收益 |
| 32 代与故障恢复 | 索引变化路径、保留切点、独立分支和有界 GC 已验证；扩展到更长寿命及多控制会话 |
| 固定真实 Agent 命令回放 | 提供可重复的工具轨迹；controller 在线调度、推理重叠和部署容量另行测量 |

当前数据见[性能总结](../../idaxfs/PERFORMANCE.md)，计时见[checkpoint 与 restore](../../idaxfs/NATIVE-CHECKPOINT.md)，功能证据见[验证](../../idaxfs/TESTING.md)。动机与外部任务分别由 [motivation 结果索引](../../../moti/results/README.md)和本目录的任务规划管理。

论文实验记录完整源码、构建和输入清单。当前固定实现位于 `idaxfs/build/agent-performance/reference`，运行副本位于 `idaxfs/build/agent-performance/idax`；生产文件通过直接字节比较核对。[构建与复现](../../idaxfs/BUILD.md)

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
